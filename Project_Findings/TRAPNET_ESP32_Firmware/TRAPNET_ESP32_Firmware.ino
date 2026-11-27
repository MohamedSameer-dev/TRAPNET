/*
 * TRAPNET - Live mmWave Radar Wave + Human Interruption OLED Visualizer + Edge AI Link
 * Connections:
 *   IR Sensor #1 (Door)    -> GPIO 4   (5V Rail)
 *   SW-420 #1 (Door)       -> GPIO 34  (3.3V Rail)
 *   SW-420 #2 (Window)     -> GPIO 39  (3.3V Rail - labeled VN)
 *   LD2410C Radar TX       -> GPIO 16  (RX2 @ 115200 baud)
 *   LD2410C Radar RX       -> GPIO 17  (TX2 @ 115200 baud)
 *   LD2410C Radar OUT      -> GPIO 14
 *   0.96" OLED SDA         -> GPIO 21  (3.3V Rail)
 *   0.96" OLED SCL         -> GPIO 22  (3.3V Rail)
 */

#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <math.h>

#define SCREEN_WIDTH  128
#define SCREEN_HEIGHT 64
#define OLED_ADDR     0x3C   // Most 0.96" OLEDs use 0x3C (if blank, try 0x3D)
Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, -1);
bool oledReady = false;

#define PIN_IR_DOOR     4
#define PIN_VIB_DOOR    34
#define PIN_VIB_WINDOW  39
#define PIN_RADAR_OUT   14
#define PIN_RADAR_RX2   16
#define PIN_RADAR_TX2   17
#define PIN_LED         2

volatile bool vibDoorFlag = false;
volatile bool vibWindowFlag = false;

unsigned long lastDoorVibTime = 0;
unsigned long lastWindowVibTime = 0;
unsigned long lastIrPrintTime = 0;
unsigned long vibBannerUntil = 0;
unsigned long irBannerUntil = 0;
unsigned long lastOledUpdate = 0;
unsigned long lastSerialPrint = 0;
int lastIrRawState = HIGH;

// Edge AI Link State (controlled by Python YOLO26 + SSIM bridge over USB)
String edgeMode = "NONE"; // NONE | ARMED | LOCK | TAMPER
unsigned long edgeLastCmdTime = 0;

// Radar live metrics
uint8_t  radarTargetState = 0;  // 0=Clear, 1=Moving, 2=Breathing, 3=Move+Stat
uint16_t moveDistCm = 0, statDistCm = 0, detDistCm = 0;
uint8_t  moveEnergy = 0, statEnergy = 0;
uint16_t smoothDistCm = 80;
bool     uartFrameReceived = false;

// Animation phase
float wavePhase = 0.0f;

void IRAM_ATTR onDoorVibration()   { vibDoorFlag = true; }
void IRAM_ATTR onWindowVibration() { vibWindowFlag = true; }

void readEdgeSerialCommands(unsigned long now) {
  while (Serial.available()) {
    String cmd = Serial.readStringUntil('\n');
    cmd.trim();
    if (cmd.startsWith("CMD:LOCK")) {
      edgeMode = "LOCK";
      edgeLastCmdTime = now;
    } else if (cmd.startsWith("CMD:TAMPER")) {
      edgeMode = "TAMPER";
      edgeLastCmdTime = now;
    } else if (cmd.startsWith("CMD:ARMED")) {
      edgeMode = "ARMED";
      edgeLastCmdTime = now;
    }
  }
  // Auto-clear Edge override if Python bridge stopped for >10s
  if (edgeMode != "NONE" && (now - edgeLastCmdTime > 10000)) {
    edgeMode = "NONE";
  }
}

void readRadarUART() {
  static uint8_t buf[64];
  static uint8_t idx = 0;
  static uint8_t matchStep = 0;
  const uint8_t header[4] = {0xF4, 0xF3, 0xF2, 0xF1};

  while (Serial2.available()) {
    uint8_t b = Serial2.read();

    if (matchStep < 4) {
      if (b == header[matchStep]) {
        matchStep++;
        if (matchStep == 4) idx = 0;
      } else {
        matchStep = (b == header[0]) ? 1 : 0;
      }
      continue;
    }

    if (idx < sizeof(buf)) {
      buf[idx++] = b;
    } else {
      matchStep = 0;
      idx = 0;
      continue;
    }

    if (idx >= 2) {
      uint16_t dataLen = buf[0] | (buf[1] << 8);
      if (dataLen > 45 || dataLen < 10) {
        matchStep = 0;
        idx = 0;
        continue;
      }
      if (idx == (2 + dataLen + 4)) {
        if (buf[2 + dataLen]     == 0xF8 && buf[2 + dataLen + 1] == 0xF7 &&
            buf[2 + dataLen + 2] == 0xF6 && buf[2 + dataLen + 3] == 0xF5 &&
            buf[2] == 0x02 && buf[3] == 0xAA) {

          radarTargetState = buf[4];
          moveDistCm       = buf[5] | (buf[6] << 8);
          moveEnergy       = buf[7];
          statDistCm       = buf[8] | (buf[9] << 8);
          statEnergy       = buf[10];
          detDistCm        = buf[11] | (buf[12] << 8);
          uartFrameReceived = true;

          // Pick cleanest valid distance (ignore corrupted spikes > 600 cm)
          uint16_t rawValid = 0;
          if (detDistCm > 0 && detDistCm <= 600)       rawValid = detDistCm;
          else if (statDistCm > 0 && statDistCm <= 600) rawValid = statDistCm;
          else if (moveDistCm > 0 && moveDistCm <= 600) rawValid = moveDistCm;

          if (rawValid > 0) {
            smoothDistCm = (smoothDistCm * 3 + rawValid) / 4; // Smooth motion
          }
        }
        matchStep = 0;
        idx = 0;
      }
    }
  }
}

void drawHumanFigure(int cx, int groundY, bool isMoving, bool isBreathing, float phase) {
  int walkOffset = isMoving ? (int)(sin(phase * 2.2f) * 4.0f) : 0;

  // Head
  display.fillCircle(cx, groundY - 26, 3, SSD1306_WHITE);
  // Torso (pulsing chest dot when stationary breathing is detected!)
  display.drawLine(cx, groundY - 23, cx, groundY - 11, SSD1306_WHITE);
  if (isBreathing && ((int)(phase * 2.0f) % 2 == 0)) {
    display.fillCircle(cx, groundY - 18, 2, SSD1306_WHITE);
  }
  // Arms
  int armY = isMoving ? (groundY - 22 + walkOffset / 2) : (groundY - 14);
  display.drawLine(cx, groundY - 20, cx - 6, armY, SSD1306_WHITE);
  display.drawLine(cx, groundY - 20, cx + 6, armY, SSD1306_WHITE);
  // Legs
  display.drawLine(cx, groundY - 11, cx - 5 - walkOffset, groundY, SSD1306_WHITE);
  display.drawLine(cx, groundY - 11, cx + 5 + walkOffset, groundY, SSD1306_WHITE);

  int echoPulse = ((int)(phase * 3.0f)) % 10;
  display.drawPixel(cx - 10 - echoPulse, groundY - 18, SSD1306_WHITE);
  display.drawLine(cx - 11 - echoPulse, groundY - 21, cx - 11 - echoPulse, groundY - 15, SSD1306_WHITE);
}

void drawOLEDVisualizer(unsigned long now) {
  if (!oledReady) return;

  bool irActive  = (now < irBannerUntil);
  bool vibActive = (now < vibBannerUntil);
  bool edgeLock  = (edgeMode == "LOCK");
  bool edgeTamp  = (edgeMode == "TAMPER");
  bool humanPresent = uartFrameReceived ? (radarTargetState > 0) : (digitalRead(PIN_RADAR_OUT) == HIGH);
  bool isMoving     = (radarTargetState == 1 || radarTargetState == 3);
  bool isBreathing  = (radarTargetState == 2 || radarTargetState == 3);

  display.clearDisplay();

  // ---------------- 1. TOP STATUS BAR (y = 0..12) ----------------
  if (edgeLock || edgeTamp || humanPresent || irActive || vibActive) {
    display.fillRect(0, 0, 128, 12, SSD1306_WHITE);
    display.setTextColor(SSD1306_BLACK);
  } else {
    display.drawFastHLine(0, 12, 128, SSD1306_WHITE);
    display.setTextColor(SSD1306_WHITE);
  }

  display.setTextSize(1);
  display.setCursor(2, 2);

  if (edgeLock)          display.print("LOCKED!    ");
  else if (edgeTamp)     display.print("TAMPER! RF ");
  else if (irActive)     display.print("IR BREACH! ");
  else if (vibActive)    display.print("VIB SHOCK! ");
  else if (isMoving)     display.print("HUMAN MOVE ");
  else if (isBreathing)  display.print("BREATHING  ");
  else if (humanPresent) display.print("HUMAN DET! ");
  else                   display.print("RADAR CLEAR");

  // Right side of top bar
  display.setCursor(74, 2);
  if (humanPresent && uartFrameReceived) {
    display.print("D:");
    display.print(smoothDistCm);
    display.print("cm");
  } else if (edgeLock) {
    display.print("YOLO26+RF");
  } else {
    display.print("24GHz RF");
  }

  // ---------------- 2. RADAR EMITTER ICON (Left side) ----------------
  display.setTextColor(SSD1306_WHITE);
  display.fillRect(2, 36, 4, 10, SSD1306_WHITE);
  display.drawLine(6, 33, 6, 49, SSD1306_WHITE);
  int arcPhase = ((int)(wavePhase * 3.0f)) % 3;
  if (arcPhase >= 0) display.drawCircleHelper(6, 41, 5, 1 | 2, SSD1306_WHITE);
  if (arcPhase >= 1) display.drawCircleHelper(6, 41, 9, 1 | 2, SSD1306_WHITE);

  // ---------------- 3. MAP HUMAN POSITION (x = 40..114) ----------------
  int humanX = 82;
  if (uartFrameReceived) {
    int clampedDist = constrain((int)smoothDistCm, 15, 250);
    humanX = map(clampedDist, 15, 250, 38, 114);
  }

  // ---------------- 4. LIVE RADAR SIGNAL WAVE ----------------
  int baseY = 41;
  int prevX = 16;
  int prevY = baseY;

  for (int x = 16; x < 127; x += 2) {
    float amp = 3.5f;

    if (humanPresent) {
      int distToHuman = abs(x - humanX);
      if (distToHuman < 22) {
        float factor = (22.0f - distToHuman) / 22.0f;
        float energyBoost = isMoving ? (6.0f + moveEnergy * 0.10f) : (4.0f + statEnergy * 0.06f);
        amp += factor * energyBoost;
      } else if (x > humanX + 20) {
        amp = 1.5f;
      }
    }

    if (vibActive || irActive || edgeLock) {
      amp += 5.0f * sin(wavePhase * 5.0f + x * 0.4f);
    }

    float freq = (humanPresent && abs(x - humanX) < 18) ? 0.38f : 0.18f;
    int y = baseY + (int)(amp * sin(x * freq - wavePhase));
    y = constrain(y, 15, 62);

    display.drawLine(prevX, prevY, x, y, SSD1306_WHITE);
    prevX = x;
    prevY = y;
  }

  // ---------------- 5. DRAW HUMAN INTERRUPTING THE WAVE ----------------
  if (humanPresent) {
    display.fillRect(humanX - 7, 32, 15, 30, SSD1306_BLACK);
    drawHumanFigure(humanX, 61, isMoving, isBreathing, wavePhase);
  }

  if (humanPresent && uartFrameReceived) {
    display.setCursor(2, 55);
    display.print("M:");
    display.print(moveEnergy);
    display.print("% B:");
    display.print(statEnergy);
    display.print("%");
  }

  display.display();
}

void setup() {
  Serial.begin(115200);
  Serial.setTimeout(15);
  Serial2.begin(115200, SERIAL_8N1, PIN_RADAR_RX2, PIN_RADAR_TX2);

  Wire.begin(21, 22);
  Wire.setClock(400000);

  if (display.begin(SSD1306_SWITCHCAPVCC, OLED_ADDR)) {
    oledReady = true;
    display.clearDisplay();
    display.setTextSize(1);
    display.setTextColor(SSD1306_WHITE);
    display.setCursor(16, 20);
    display.println("TRAPNET RADAR");
    display.setCursor(16, 34);
    display.println("24GHz RF READY...");
    display.display();
    delay(800);
  } else {
    Serial.println("❌ OLED not found at 0x3C! Check SDA->GPIO21, SCL->GPIO22, VCC->3.3V");
  }

  pinMode(PIN_IR_DOOR, INPUT_PULLUP);
  pinMode(PIN_VIB_DOOR, INPUT);
  pinMode(PIN_VIB_WINDOW, INPUT);
  pinMode(PIN_RADAR_OUT, INPUT);
  pinMode(PIN_LED, OUTPUT);

  attachInterrupt(digitalPinToInterrupt(PIN_VIB_DOOR), onDoorVibration, RISING);
  attachInterrupt(digitalPinToInterrupt(PIN_VIB_WINDOW), onWindowVibration, RISING);

  Serial.println("=== TRAPNET Step 5: OLED Radar + IR + SW-420 + Edge AI Link Active ===");
}

void loop() {
  unsigned long now = millis();
  readRadarUART();
  readEdgeSerialCommands(now);

  // Check IR Door Breach (Active LOW)
  int irRaw = digitalRead(PIN_IR_DOOR);
  bool irTriggered = (irRaw == LOW);
  if (irTriggered) {
    irBannerUntil = now + 1500;
    if (lastIrRawState == HIGH || (now - lastIrPrintTime > 600)) {
      lastIrPrintTime = now;
      Serial.println("🚨 [IR DOOR] Beam BROKEN! Intruder at door! (GPIO 4 = LOW)");
    }
  } else if (lastIrRawState == LOW) {
    Serial.println("✅ [IR DOOR] Beam restored / clear (GPIO 4 = HIGH)");
  }
  lastIrRawState = irRaw;

  // Check SW-420 Vibrations
  if (vibDoorFlag) {
    vibDoorFlag = false;
    if (now - lastDoorVibTime > 300) {
      lastDoorVibTime = now;
      vibBannerUntil = now + 1000;
      Serial.println("💥 [VIB #1 - DOOR] Shock detected!");
    }
  }
  if (vibWindowFlag) {
    vibWindowFlag = false;
    if (now - lastWindowVibTime > 300) {
      lastWindowVibTime = now;
      vibBannerUntil = now + 1000;
      Serial.println("💥 [VIB #2 - WINDOW] Shock detected!");
    }
  }

  // Refresh OLED animation (~28 FPS)
  if (now - lastOledUpdate >= 35) {
    lastOledUpdate = now;
    wavePhase += 0.35f;
    if (wavePhase > 628.0f) wavePhase = 0.0f;
    drawOLEDVisualizer(now);
  }

  // Update LED & Serial status every 600ms
  bool humanPresent = uartFrameReceived ? (radarTargetState > 0) : (digitalRead(PIN_RADAR_OUT) == HIGH);
  digitalWrite(PIN_LED, (humanPresent || irTriggered || edgeMode == "LOCK") ? HIGH : LOW);

  if (now - lastSerialPrint >= 600) {
    lastSerialPrint = now;
    Serial.print("📡 Radar: ");
    Serial.print(humanPresent ? "HUMAN" : "CLEAR");
    Serial.print(" | Dist=");
    Serial.print(smoothDistCm);
    Serial.print("cm | MoveE=");
    Serial.print(moveEnergy);
    Serial.print("% | BreathE=");
    Serial.print(statEnergy);
    Serial.print("% | IR(G4)=");
    Serial.println(irTriggered ? "LOW(BREACH)" : "HIGH(Clear)");
  }

  delay(2);
}
