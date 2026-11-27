import os
import re
import json
import time
import threading
import subprocess
from collections import deque
from datetime import datetime

import cv2
import numpy as np
import serial
import serial.tools.list_ports
from flask import Flask, Response, jsonify, render_template, request
from ultralytics import YOLO

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
MODEL_NAME = "yolo26n.pt"

app = Flask(__name__)

# -----------------------------------------------------------------------------
# DEFAULT CONFIGURATION (Saved to config.json)
# -----------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "camera_source": "0",          # Change to rtsp://user:pass@192.168.1.x:554/... via UI
    "serial_port": "COM9",         # ESP32 USB COM Port
    "baud_rate": 115200,
    "yolo_conf": 0.30,
    "ssim_tamper_threshold": 0.35, # Trigger tamper if SSIM drops below 0.35
    "brightness_min": 22.0         # Trigger tamper if mean brightness < 22 (covered lens)
}

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                merged = dict(DEFAULT_CONFIG)
                merged.update(data)
                return merged
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)

def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

config = load_config()

# -----------------------------------------------------------------------------
# SHARED SYSTEM STATE
# -----------------------------------------------------------------------------
state_lock = threading.RLock()
state = {
    "camera_connected": False,
    "camera_source": config["camera_source"],
    "camera_error": "",
    "fps": 0.0,
    "model_name": MODEL_NAME,

    # Vision AI (YOLO26)
    "yolo_person_detected": False,
    "yolo_confidence": 0.0,
    "yolo_count": 0,

    # Optical Anti-Tamper (OpenCV SSIM + Brightness)
    "ssim_score": 1.0,
    "brightness": 128.0,
    "baseline_ready": False,
    "tamper_detected": False,

    # ESP32 Hardware Sensors
    "serial_connected": False,
    "serial_port": config["serial_port"],
    "radar_present": False,
    "radar_dist_cm": 0,
    "radar_move_e": 0,
    "radar_breath_e": 0,
    "ir_breach": False,
    "vib_door": False,
    "vib_window": False,
    "last_ir_time": 0.0,
    "last_vib_time": 0.0,

    # Multi-Modal Fusion & Containment
    "threat_score": 0.0,
    "lockdown_active": False,
    "failover_active": False,
    "system_mode": "ARMED",   # ARMED | TAMPER_FAILOVER | LOCKDOWN_ENGAGED
    "logs": deque(maxlen=40),
    "esp_logs": deque(maxlen=25)
}

latest_jpeg = None
jpeg_lock = threading.Lock()

capture_baseline_flag = True
serial_cmd_queue = deque(maxlen=16)
camera_restart_flag = threading.Event()
serial_restart_flag = threading.Event()

def add_log(msg, level="INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    entry = f"[{ts}] [{level}] {msg}"
    with state_lock:
        if not state["logs"] or state["logs"][0] != entry:
            state["logs"].appendleft(entry)

# -----------------------------------------------------------------------------
# SSIM HELPER (Fast OpenCV implementation matching IEEE paper formula)
# -----------------------------------------------------------------------------
def compute_ssim(img1_gray, img2_gray):
    img1 = img1_gray.astype(np.float64)
    img2 = img2_gray.astype(np.float64)
    C1 = (0.01 * 255) ** 2
    C2 = (0.03 * 255) ** 2

    kernel = (11, 11)
    sigma = 1.5
    mu1 = cv2.GaussianBlur(img1, kernel, sigma)
    mu2 = cv2.GaussianBlur(img2, kernel, sigma)

    mu1_sq = mu1 * mu1
    mu2_sq = mu2 * mu2
    mu1_mu2 = mu1 * mu2

    sigma1_sq = cv2.GaussianBlur(img1 * img1, kernel, sigma) - mu1_sq
    sigma2_sq = cv2.GaussianBlur(img2 * img2, kernel, sigma) - mu2_sq
    sigma12 = cv2.GaussianBlur(img1 * img2, kernel, sigma) - mu1_mu2

    num = (2.0 * mu1_mu2 + C1) * (2.0 * sigma12 + C2)
    den = (mu1_sq + mu2_sq + C1) * (sigma1_sq + sigma2_sq + C2)
    ssim_map = num / (den + 1e-12)
    return float(np.mean(ssim_map))

# -----------------------------------------------------------------------------
# ESP32 SERIAL BRIDGE THREAD
# -----------------------------------------------------------------------------
RADAR_RE = re.compile(
    r"Radar:\s*(HUMAN|CLEAR)\s*\|\s*Dist=(\d+)cm\s*\|\s*MoveE=(\d+)%\s*\|\s*BreathE=(\d+)%"
)
IR_STATUS_RE = re.compile(r"IR\(G4\)=(LOW\(BREACH\)|HIGH\(Clear\))")

def serial_worker():
    ser = None
    last_sent_mode = None
    while True:
        if serial_restart_flag.is_set():
            serial_restart_flag.clear()
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
                ser = None

        if ser is None:
            port_name = config.get("serial_port", "COM9")
            try:
                ser = serial.Serial(port_name, int(config.get("baud_rate", 115200)), timeout=0.2)
                with state_lock:
                    state["serial_connected"] = True
                    state["serial_port"] = port_name
                add_log(f"Connected to ESP32 on {port_name}", "HW")
                last_sent_mode = None
            except Exception:
                with state_lock:
                    state["serial_connected"] = False
                time.sleep(2.0)
                continue

        # Send commands from Edge AI to ESP32 OLED
        try:
            with state_lock:
                mode = state["system_mode"]
                yolo_on = state["yolo_person_detected"]
                yolo_conf = int(state["yolo_confidence"] * 100)

            while serial_cmd_queue:
                cmd = serial_cmd_queue.popleft()
                ser.write((cmd + "\n").encode("utf-8"))

            if mode != last_sent_mode:
                last_sent_mode = mode
                if mode == "LOCKDOWN_ENGAGED":
                    ser.write(f"CMD:LOCK:{yolo_conf}\n".encode("utf-8"))
                elif mode == "TAMPER_FAILOVER":
                    ser.write(b"CMD:TAMPER\n")
                else:
                    ser.write(b"CMD:ARMED\n")
        except Exception:
            try:
                ser.close()
            except Exception:
                pass
            ser = None
            with state_lock:
                state["serial_connected"] = False
            continue

        # Read lines from ESP32
        try:
            if ser.in_waiting > 0:
                raw_line = ser.readline().decode("utf-8", errors="ignore").strip()
                if raw_line:
                    with state_lock:
                        state["esp_logs"].appendleft(raw_line)
                    now = time.time()

                    m = RADAR_RE.search(raw_line)
                    if m:
                        with state_lock:
                            state["radar_present"] = (m.group(1) == "HUMAN")
                            state["radar_dist_cm"] = int(m.group(2))
                            state["radar_move_e"] = int(m.group(3))
                            state["radar_breath_e"] = int(m.group(4))

                    ir_m = IR_STATUS_RE.search(raw_line)
                    if ir_m:
                        with state_lock:
                            is_low = "LOW" in ir_m.group(1)
                            state["ir_breach"] = is_low
                            if is_low:
                                state["last_ir_time"] = now

                    if "[IR DOOR] Beam BROKEN" in raw_line:
                        with state_lock:
                            state["ir_breach"] = True
                            state["last_ir_time"] = now
                        add_log("IR Door Beam Breached (GPIO 4)!", "SENSOR")
                    elif "[IR DOOR] Beam restored" in raw_line:
                        with state_lock:
                            state["ir_breach"] = False

                    if "[VIB #1 - DOOR]" in raw_line:
                        with state_lock:
                            state["vib_door"] = True
                            state["last_vib_time"] = now
                        add_log("Door Vibration Shock Detected (GPIO 34)!", "SENSOR")

                    if "[VIB #2 - WINDOW]" in raw_line:
                        with state_lock:
                            state["vib_window"] = True
                            state["last_vib_time"] = now
                        add_log("Window Vibration Shock Detected (GPIO 39)!", "SENSOR")
            else:
                time.sleep(0.02)
        except Exception:
            try:
                ser.close()
            except Exception:
                pass
            ser = None
            with state_lock:
                state["serial_connected"] = False

# -----------------------------------------------------------------------------
# VISION AI (YOLO26 + OPENCV SSIM) + FUSION WORKER THREAD
# -----------------------------------------------------------------------------
def make_placeholder_frame(title, subtitle):
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    img[:] = (18, 22, 32)
    cv2.putText(img, title, (36, 155), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (56, 189, 248), 2)
    cv2.putText(img, subtitle, (36, 200), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (180, 195, 215), 1)
    _, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    return buf.tobytes()

class LatestFrameGrabber:
    """Continuously drains OpenCV capture frames in a daemon thread to eliminate RTSP buffer lag."""
    def __init__(self, cap):
        self.cap = cap
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.frame = None
        self.ok = False
        self.frame_seq = 0
        self.last_returned_seq = 0
        self.stopped = False
        self.thread = None
        if self.cap is not None and self.cap.isOpened():
            self.thread = threading.Thread(target=self._reader, daemon=True)
            self.thread.start()

    def _reader(self):
        try:
            while not self.stopped:
                ok, frame = self.cap.read()
                with self.cond:
                    if self.stopped:
                        break
                    if not ok or frame is None:
                        self.ok = False
                        self.frame = None
                        self.frame_seq += 1
                        self.cond.notify_all()
                        break
                    self.ok = True
                    self.frame = frame
                    self.frame_seq += 1
                    self.cond.notify_all()
        finally:
            if self.cap is not None:
                try:
                    self.cap.release()
                except Exception:
                    pass
                self.cap = None

    def isOpened(self):
        return self.cap is not None and self.cap.isOpened() and not self.stopped

    def read(self):
        with self.cond:
            if self.frame_seq == self.last_returned_seq and not self.stopped:
                self.cond.wait(timeout=4.5)
            if self.stopped or not self.ok or self.frame is None:
                return False, None
            if self.frame_seq == self.last_returned_seq:
                return False, None
            self.last_returned_seq = self.frame_seq
            return True, self.frame.copy()

    def release(self):
        with self.cond:
            self.stopped = True
            self.cond.notify_all()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1.5)
        if self.thread is None and self.cap is not None:
            try:
                self.cap.release()
            except Exception:
                pass
            self.cap = None


def open_camera_stream(src):
    if src.isdigit():
        cap = cv2.VideoCapture(int(src), cv2.CAP_DSHOW)
    else:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
            "rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|max_delay;0|stimeout;4000000"
        )
        cap = cv2.VideoCapture(
            src,
            cv2.CAP_FFMPEG,
            [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000],
        )
    if cap.isOpened():
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    return LatestFrameGrabber(cap)

def vision_worker():
    global latest_jpeg, capture_baseline_flag

    add_log(f"Loading Ultralytics model: {MODEL_NAME}...", "AI")
    try:
        model = YOLO(MODEL_NAME)
        add_log(f"Loaded {MODEL_NAME} successfully!", "AI")
    except Exception as e:
        add_log(f"Fallback to yolov8n.pt ({e})", "WARN")
        model = YOLO("yolov8n.pt")

    cap = None
    baseline_gray = None
    prev_t = time.time()
    last_mode = "ARMED"
    tamper_streak = 0

    while True:
        if camera_restart_flag.is_set():
            camera_restart_flag.clear()
            if cap is not None:
                cap.release()
                cap = None
            baseline_gray = None
            capture_baseline_flag = True

        src = str(config.get("camera_source", "0")).strip()
        if cap is None or not cap.isOpened():
            with state_lock:
                state["camera_connected"] = False
                state["camera_source"] = src
            latest_jpeg = make_placeholder_frame(
                "Connecting to Camera...",
                f"Source: {src[:52]}"
            )
            cap = open_camera_stream(src)
            if not cap.isOpened():
                with state_lock:
                    state["camera_error"] = "Unable to open camera/RTSP stream. Check IP/URL."
                time.sleep(2.0)
                continue
            with state_lock:
                state["camera_connected"] = True
                state["camera_error"] = ""
            add_log(f"Camera stream active: {src}", "CAM")
            capture_baseline_flag = True

        ok, frame = cap.read()
        if not ok or frame is None:
            with state_lock:
                state["camera_connected"] = False
                state["camera_error"] = "Lost frame from camera. Reconnecting..."
            cap.release()
            cap = None
            time.sleep(1.0)
            continue

        # Resize consistently for crisp mobile streaming & fast inference
        frame = cv2.resize(frame, (640, 360))
        now = time.time()

        # 1. Optical Anti-Tamper Check (SSIM + Brightness)
        small_gray = cv2.cvtColor(cv2.resize(frame, (160, 90)), cv2.COLOR_BGR2GRAY)
        brightness = float(np.mean(small_gray))

        if capture_baseline_flag or baseline_gray is None:
            baseline_gray = small_gray.copy()
            capture_baseline_flag = False
            with state_lock:
                state["baseline_ready"] = True
            add_log("Captured clean camera optical baseline for SSIM.", "CAM")

        ssim_val = compute_ssim(baseline_gray, small_gray)
        # Tamper triggers on severe lens occlusion/darkness or extreme uniform obstruction
        raw_tamper = (
            brightness < float(config.get("brightness_min", 22.0))
            or (ssim_val < float(config.get("ssim_tamper_threshold", 0.35)) and np.std(small_gray) < 18.0)
        )
        if raw_tamper:
            tamper_streak = min(tamper_streak + 1, 10)
        else:
            tamper_streak = max(tamper_streak - 1, 0)
        tamper_detected = (tamper_streak >= 3)

        # 2. YOLO26 Vision AI Inference (All 80 COCO classes; Class 0 'person' drives threat score)
        conf_thresh = float(config.get("yolo_conf", 0.30))
        results = model.predict(
            frame,
            conf=conf_thresh,
            verbose=False,
            imgsz=416
        )

        person_count = 0
        best_conf = 0.0
        extra_boxes = 0
        if results and len(results) > 0 and results[0].boxes is not None:
            names = results[0].names or getattr(model, "names", {})
            for box in results[0].boxes:
                cls_id = int(box.cls[0])
                conf = float(box.conf[0])
                x1, y1, x2, y2 = map(int, box.xyxy[0])
                cls_name = names.get(cls_id, str(cls_id)) if isinstance(names, dict) else str(cls_id)

                if cls_id == 0:  # Class 0 = person (drives multi-modal S_vision intrusion score)
                    person_count += 1
                    best_conf = max(best_conf, conf)
                    cv2.rectangle(frame, (x1, y1), (x2, y2), (34, 197, 94), 2)
                    label = f"YOLO26 Person {conf*100:.0f}%"
                    cv2.rectangle(frame, (x1, max(0, y1 - 24)), (min(640, x1 + 205), y1), (34, 197, 94), -1)
                    cv2.putText(frame, label, (x1 + 4, max(16, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 2)
                elif extra_boxes < 4 and conf >= max(conf_thresh, 0.35):
                    # Highlight visible non-person objects in cyan so examiners see live AI inference
                    extra_boxes += 1
                    cv2.rectangle(frame, (x1, y1), (x2, y2), (245, 190, 56), 1)
                    label = f"AI: {cls_name} {conf*100:.0f}%"
                    cv2.rectangle(frame, (x1, max(0, y1 - 20)), (min(640, x1 + 175), y1), (245, 190, 56), -1)
                    cv2.putText(frame, label, (x1 + 4, max(14, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 1)

        # 3. Compute Multi-Modal Fusion Threat Score S_threat
        with state_lock:
            now_t = time.time()
            # Decay transient IR / Vibration pulses after 2.5s
            ir_active = state["ir_breach"] or ((now_t - state["last_ir_time"]) < 2.5)
            vib_active = ((now_t - state["last_vib_time"]) < 2.5)
            if not vib_active:
                state["vib_door"] = False
                state["vib_window"] = False

            # Scale sensor inputs to [0..10] for Paper Formula:
            # S_threat = 0.40*S_rf + 0.45*S_vision + 0.15*S_vibe + S_tamper
            s_rf = 0.0
            if state["radar_present"]:
                s_rf = max(6.5, min(10.0, max(state["radar_move_e"], state["radar_breath_e"]) / 10.0))
            s_vision = best_conf * 10.0 if person_count > 0 else 0.0
            s_vibe = 10.0 if (ir_active or vib_active) else 0.0
            s_tamper = 5.0 if tamper_detected else 0.0

            s_threat = round(0.40 * s_rf + 0.45 * s_vision + 0.15 * s_vibe + s_tamper, 2)

            if tamper_detected and not state["radar_present"]:
                mode = "TAMPER_FAILOVER"
            elif s_threat >= 5.0:
                mode = "LOCKDOWN_ENGAGED"
            elif tamper_detected:
                mode = "TAMPER_FAILOVER"
            else:
                mode = "ARMED"

            dt = max(1e-3, now - prev_t)
            prev_t = now
            fps = 1.0 / dt

            state["fps"] = round(0.8 * state["fps"] + 0.2 * fps, 1)
            state["yolo_person_detected"] = (person_count > 0)
            state["yolo_confidence"] = round(best_conf, 3)
            state["yolo_count"] = person_count
            state["ssim_score"] = round(ssim_val, 3)
            state["brightness"] = round(brightness, 1)
            state["tamper_detected"] = tamper_detected
            state["failover_active"] = tamper_detected
            state["threat_score"] = s_threat
            state["lockdown_active"] = (s_threat >= 5.0)
            state["system_mode"] = mode

            log_msg = None
            if mode != last_mode:
                last_mode = mode
                if mode == "LOCKDOWN_ENGAGED":
                    log_msg = (f"THREAT CONFIRMED (Score {s_threat}) -> LOCKDOWN!", "ALERT")
                elif mode == "TAMPER_FAILOVER":
                    log_msg = ("OPTICAL TAMPER DETECTED -> Failover to mmWave Radar!", "WARN")
                else:
                    log_msg = ("System returned to ARMED state.", "INFO")
        if log_msg:
            add_log(log_msg[0], log_msg[1])

        # Draw crisp HUD Overlay on video stream
        hud_color = (239, 68, 68) if mode == "LOCKDOWN_ENGAGED" else ((245, 158, 11) if tamper_detected else (15, 23, 42))
        cv2.rectangle(frame, (0, 0), (640, 32), hud_color, -1)
        hud_text = f"TRAPNET | {mode} | S_threat: {s_threat:.1f}/10 | SSIM: {ssim_val:.2f} | {state['fps']} FPS"
        cv2.putText(frame, hud_text, (10, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (255, 255, 255), 2)

        if tamper_detected:
            cv2.rectangle(frame, (10, 42), (630, 82), (0, 0, 180), -1)
            cv2.putText(frame, "CAMERA TAMPERED! FAILOVER TO RF RADAR", (24, 68), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (255, 255, 255), 2)

        _, jpg = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        with jpeg_lock:
            latest_jpeg = jpg.tobytes()

# -----------------------------------------------------------------------------
# FLASK ROUTES
# -----------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")

def mjpeg_generator():
    while True:
        with jpeg_lock:
            frame_bytes = latest_jpeg
        if frame_bytes is not None:
            yield (b"--frame\r\n"
                   b"Content-Type: image/jpeg\r\n\r\n" + frame_bytes + b"\r\n")
        time.sleep(0.04)

@app.route("/video_feed")
def video_feed():
    return Response(mjpeg_generator(), mimetype="multipart/x-mixed-replace; boundary=frame")

@app.route("/api/status")
def api_status():
    with state_lock:
        payload = {
            k: (list(v) if isinstance(v, deque) else v)
            for k, v in state.items()
        }
    ports = [p.device for p in serial.tools.list_ports.comports()]
    payload["available_ports"] = ports
    return jsonify(payload)

@app.route("/api/config", methods=["POST"])
def api_update_config():
    data = request.get_json(force=True)
    if "camera_source" in data:
        config["camera_source"] = str(data["camera_source"]).strip()
        camera_restart_flag.set()
    if "serial_port" in data:
        config["serial_port"] = str(data["serial_port"]).strip()
        serial_restart_flag.set()
    save_config(config)
    add_log(f"Updated settings: Cam={config['camera_source']} | COM={config['serial_port']}", "CFG")
    return jsonify({"ok": True, "config": config})

@app.route("/api/baseline", methods=["POST"])
def api_capture_baseline():
    global capture_baseline_flag
    capture_baseline_flag = True
    return jsonify({"ok": True})

@app.route("/api/test_lock", methods=["POST"])
def api_test_lock():
    data = request.get_json(force=True)
    action = data.get("action", "LOCK")
    serial_cmd_queue.append(f"CMD:{action}")
    add_log(f"Manual command sent to ESP32: {action}", "CMD")
    return jsonify({"ok": True})

def get_local_ips():
    import socket
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips or ["127.0.0.1"]

if __name__ == "__main__":
    t_ser = threading.Thread(target=serial_worker, daemon=True)
    t_vis = threading.Thread(target=vision_worker, daemon=True)
    t_ser.start()
    t_vis.start()

    ports = [p.device for p in serial.tools.list_ports.comports()]
    print("\n========================================================")
    print("  TRAPNET Edge AI Bridge & Mobile Dashboard Starting...")
    print(f"  Detected USB COM Ports: {ports or ['None found']}")
    print("  Open this URL on your Smartphone Chrome (same Wi-Fi):")
    for ip in get_local_ips():
        print(f"  -> http://{ip}:5000")
    print("========================================================\n")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
