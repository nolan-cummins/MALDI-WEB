#include <AccelStepper.h>

// Stage firmware for MALDI-WEB (Arduino UNO R4 WiFi + Protoneer V3 CNC shield).
// Copied from MALDI/Arduino/maldi.ino; app/stage.py is the host side.
//
// 104.73 - 42.33 = 62.4 mm / 100,000 steps = 1602.564103 steps/mm (Y)
// 107.42 - 44.78 = 62.64 mm / 100,000 steps = 1596.42401 steps/mm (X)
// 49.5 - 19.14 = 30.36 / 50,000 steps = 1646.903821 steps/mm (A/Z)
// Average = 1630.077217 steps/mm, 1.630077217 steps/um (0.6135 um/step)
//
// Protocol (115200 baud, '\n'-terminated):
//   in   S                      stop: setpoints = current positions
//        Z                      zero all axes
//        A:<axis>:<sp>[:spd[:acc]]   move one axis (X, Y, A) to absolute <sp>
//        C:<x>:<y>:<a>[:spd[:acc]]   move all three
//        D:SPEED:<v> / D:ACCEL:<v>   defaults for moves that give none
//   out  P:X:Y:Z:Xs:Ys:Zs:Xspd:Yspd:Zspd:Xacc:Yacc:Zacc:millis   (14 fields)
//
// Telemetry: every TELEM_MOVING_MS while any axis moves, every TELEM_IDLE_MS
// at rest, and AT ONCE when a move ends or a command changes a setpoint. The
// host learns a move has finished within one line's transmit time (~9 ms)
// instead of up to 250 ms later.
//
// Rate ceiling: a line is ~100 bytes and 115200 baud carries ~11.5 kB/s, so
// 100 lines/s would fill the link (and a full TX buffer blocks loop(), which
// stalls the steppers). 50 Hz uses under half of it. Faster needs a faster
// baud here AND in app/stage.py.

#define TELEM_MOVING_MS 20    // 50 Hz while moving (was 33, ~30 Hz)
#define TELEM_IDLE_MS   100   // 10 Hz at rest (was 250, 4 Hz)

// Protoneer V3 CNC Shield Pins
#define EN_PIN 8
#define X_STEP 2
#define X_DIR  5
#define Y_STEP 3
#define Y_DIR  6
#define A_STEP 12
#define A_DIR  13

AccelStepper stepperX(AccelStepper::DRIVER, X_STEP, X_DIR);
AccelStepper stepperY(AccelStepper::DRIVER, Y_STEP, Y_DIR);
AccelStepper stepperA(AccelStepper::DRIVER, A_STEP, A_DIR);

AccelStepper* steppers[] = {&stepperX, &stepperY, &stepperA};
char axisLabels[] = {'X', 'Y', 'A'};

// Global State
long setpoints[3] = {0, 0, 0};
float defaultSpeed = 1000.0;
float defaultAccel = 500.0;
float currentAccels[3] = {500.0, 500.0, 500.0};   // AccelStepper has no getter

// Printing State Variables
unsigned long lastPrintTime = 0;
bool wasMoving = false;

void setAxis(int i, float spd, float acc) {
  steppers[i]->setMaxSpeed(spd);
  steppers[i]->setAcceleration(acc);
  currentAccels[i] = acc;
}

void setup() {
  Serial.begin(115200);
  pinMode(EN_PIN, OUTPUT);
  digitalWrite(EN_PIN, LOW);

  for (int i = 0; i < 3; i++) {
    setAxis(i, defaultSpeed, defaultAccel);
  }
}

void printPositionUpdates(bool force = false) {
  bool anyMoving = false;
  for (int i = 0; i < 3; i++) {
    if (steppers[i]->currentPosition() != setpoints[i]) anyMoving = true;
  }

  unsigned long currentMillis = millis();
  unsigned long period = anyMoving ? TELEM_MOVING_MS : TELEM_IDLE_MS;
  bool arrived = wasMoving && !anyMoving;     // the last step was just taken
  wasMoving = anyMoving;
  if (!force && !arrived && currentMillis - lastPrintTime < period) return;

  // P:X:Y:Z:Xs:Ys:Zs:Xspd:Yspd:Zspd:Xacc:Yacc:Zacc:Timestamp
  // Speeds and accelerations as whole numbers: the host only reads the first
  // six fields, and the shorter line leaves the link more headroom.
  Serial.print("P:");
  for (int i = 0; i < 3; i++) { Serial.print(steppers[i]->currentPosition()); Serial.print(":"); }
  for (int i = 0; i < 3; i++) { Serial.print(setpoints[i]); Serial.print(":"); }
  for (int i = 0; i < 3; i++) { Serial.print((long)steppers[i]->speed()); Serial.print(":"); }
  for (int i = 0; i < 3; i++) { Serial.print((long)currentAccels[i]); Serial.print(":"); }
  Serial.println(currentMillis);
  lastPrintTime = currentMillis;
}

int getAxisIndex(char axisChar) {
  if (axisChar == 'X' || axisChar == 'x') return 0;
  if (axisChar == 'Y' || axisChar == 'y') return 1;
  if (axisChar == 'A' || axisChar == 'a') return 2;
  return -1;
}

void processCommand(String cmd) {
  cmd.trim();
  if (cmd.length() == 0) return;

  if (cmd == "S" || cmd == "s") {
    for (int i = 0; i < 3; i++) {
      setpoints[i] = steppers[i]->currentPosition();
    }
    printPositionUpdates(true);
    return;
  }

  const int MAX_TOKENS = 6;
  String tokens[MAX_TOKENS];
  int tokenCount = 0;
  int startIndex = 0;

  for (int i = 0; i < (int)cmd.length() && tokenCount < MAX_TOKENS; i++) {
    if (cmd.charAt(i) == ':') {
      tokens[tokenCount++] = cmd.substring(startIndex, i);
      startIndex = i + 1;
    }
  }
  if (tokenCount < MAX_TOKENS) {
    tokens[tokenCount++] = cmd.substring(startIndex);
  }

  char cmdType = tokens[0].charAt(0);

  if ((cmdType == 'A' || cmdType == 'a') && tokenCount >= 3) {
    int axis = getAxisIndex(tokens[1].charAt(0));
    if (axis == -1) return;

    setpoints[axis] = tokens[2].toInt();
    float spd = (tokenCount >= 4) ? tokens[3].toFloat() : defaultSpeed;
    float acc = (tokenCount >= 5) ? tokens[4].toFloat() : defaultAccel;
    setAxis(axis, spd, acc);
    printPositionUpdates(true);   // echo the new setpoint at once
  }
  else if ((cmdType == 'C' || cmdType == 'c') && tokenCount >= 4) {
    setpoints[0] = tokens[1].toInt();
    setpoints[1] = tokens[2].toInt();
    setpoints[2] = tokens[3].toInt();

    float spd = (tokenCount >= 5) ? tokens[4].toFloat() : defaultSpeed;
    float acc = (tokenCount >= 6) ? tokens[5].toFloat() : defaultAccel;
    for (int i = 0; i < 3; i++) {
      setAxis(i, spd, acc);
    }
    printPositionUpdates(true);
  }
  else if ((cmdType == 'D' || cmdType == 'd') && tokenCount >= 3) {
    tokens[1].toUpperCase();
    if (tokens[1] == "SPEED") defaultSpeed = tokens[2].toFloat();
    else if (tokens[1] == "ACCEL" || tokens[1] == "ACCELERATION") defaultAccel = tokens[2].toFloat();
  }
  else if ((cmdType == 'Z' || cmdType == 'z')) {
    for (int i = 0; i < 3; i++) {
      steppers[i]->setCurrentPosition(0);
      setpoints[i] = 0;
    }
    printPositionUpdates(true); // Force broadcast
  }
}

void loop() {
  if (Serial.available()) {
    String input = Serial.readStringUntil('\n');
    processCommand(input);
  }

  for (int i = 0; i < 3; i++) {
    if (steppers[i]->targetPosition() != setpoints[i]) {
      steppers[i]->moveTo(setpoints[i]);
    }
    steppers[i]->run();
  }

  printPositionUpdates();
}
