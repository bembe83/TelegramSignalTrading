//+------------------------------------------------------------------+
//|                    Order Manager from JSON Files                 |
//|                        MetaTrader 4 Expert Advisor               |
//+------------------------------------------------------------------+
#property copyright "Bembe83"
#property link      ""
#property version   "1.12"
#property strict

// Input parameters
input string InputFolder = "input";           // Folder for input JSON files
input string ArchiveInputFolder = "archive\\input";  // Folder to move successfully processed input files
input string ArchiveErrorFolder = "archive\\error";  // Folder for failed/rejected input files
input string OutputFolder = "output";         // Folder for output ticket files
input string ArchiveOutputFolder = "archive\\output"; // Folder to archive processed output files
input int CheckInterval = 5000;               // Check interval in milliseconds

// Global variables
int lastCheckTime = 0;
string LogFilePath = "orders_errors.log";
string LastProcessingStage = "";
string LastProcessingError = "";
int LastProcessingErrorCode = 0;

// Structure for order data
struct OrderData {
    string action;
    string msg_id;
    int ticket;
    string symbol;
    int type;
    double volume;
    double price;
    double sl;
    double tp;
    string strategy_role;
    string parent_msg_id;
    string trigger_parent_leg;
    string post_tp1_mode;
    double post_tp1_offset_pips;
    double post_tp1_pip_size;
    double post_tp1_trigger_price;
};

//+------------------------------------------------------------------+
//| Expert initialization function                                   |
//+------------------------------------------------------------------+
int OnInit() {
    int timerSeconds = MathMax(1, CheckInterval / 1000);

    Print("[OnInit] Expert Advisor initialized");
    Print("[OnInit] Check interval: ", CheckInterval, "ms");
    Print("[OnInit] Input folder: ", InputFolder);
    Print("[OnInit] Archive input folder: ", ArchiveInputFolder);
    Print("[OnInit] Archive error folder: ", ArchiveErrorFolder);
    Print("[OnInit] Output folder: ", OutputFolder);
    Print("[OnInit] Archive output folder: ", ArchiveOutputFolder);

    // Ensure archive folders exist under MQL4\Files. Existing folders are harmless.
    ResetLastError();
    FolderCreate("archive");
    FolderCreate(ArchiveInputFolder);
    FolderCreate(ArchiveErrorFolder);
    ResetLastError();
    
    EventSetTimer(timerSeconds);
    Print("[OnInit] Timer set to ", timerSeconds, " seconds");
    
    return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Expert deinitialization function                                 |
//+------------------------------------------------------------------+
void OnDeinit(const int reason) {
    EventKillTimer();
}

//+------------------------------------------------------------------+
//| Expert tick function                                             |
//+------------------------------------------------------------------+
void OnTick() {
    // Price-sensitive runner protection should not wait for the file timer.
    ManageRunnerStops();
}

//+------------------------------------------------------------------+
//| Timer function                                                   |
//+------------------------------------------------------------------+
void OnTimer() {
    ProcessFiles();
    ManageRunnerStops();
    // ArchiveOutputFiles(); // Disabled - keep output files in output folder for external system to read
}

//+------------------------------------------------------------------+
//| Process JSON files in input folder                               |
//+------------------------------------------------------------------+
void ClearProcessingError() {
    LastProcessingStage = "";
    LastProcessingError = "";
    LastProcessingErrorCode = 0;
}

void SetProcessingError(string stage, string errorMsg, int errorCode = 0) {
    LastProcessingStage = stage;
    LastProcessingError = errorMsg;
    LastProcessingErrorCode = errorCode;
}

string ErrorTextFileName(string jsonFileName) {
    int dot = StringFind(jsonFileName, ".json");
    if (dot >= 0) return StringSubstr(jsonFileName, 0, dot) + ".error.txt";
    return jsonFileName + ".error.txt";
}

bool WriteErrorSidecar(string jsonFileName, OrderData &order) {
    string errorPath = ArchiveErrorFolder + "\\" + ErrorTextFileName(jsonFileName);
    int handle = FileOpen(errorPath, FILE_WRITE | FILE_TXT | FILE_ANSI);
    if (handle == INVALID_HANDLE) {
        int err = GetLastError();
        Print("[WriteErrorSidecar] Cannot create: ", errorPath, " | Error: ", err);
        return false;
    }

    datetime now = TimeCurrent();
    string timestamp = TimeToString(now, TIME_DATE) + " " + TimeToString(now, TIME_SECONDS);
    FileWriteString(handle, "Timestamp: " + timestamp + "\r\n");
    FileWriteString(handle, "Source file: " + jsonFileName + "\r\n");
    FileWriteString(handle, "Stage: " + LastProcessingStage + "\r\n");
    if (order.action != "") FileWriteString(handle, "Action: " + order.action + "\r\n");
    if (order.msg_id != "") FileWriteString(handle, "Message ID: " + order.msg_id + "\r\n");
    FileWriteString(handle, "Error: " + LastProcessingError + "\r\n");
    FileWriteString(handle, "Error code: " + IntegerToString(LastProcessingErrorCode) + "\r\n");
    FileWriteString(handle, "Result: COMMAND NOT COMPLETED\r\n");
    FileClose(handle);
    Print("[WriteErrorSidecar] Wrote: ", errorPath);
    return true;
}

void ArchiveFailedInput(string fullPath, string fileName, OrderData &order) {
    string errorDest = ArchiveErrorFolder + "\\" + fileName;

    // Write the diagnostic first so the reason is preserved even if moving the JSON fails.
    WriteErrorSidecar(fileName, order);

    if (!MoveFile(fullPath, errorDest)) {
        Print("[ProcessFiles] CRITICAL - Failed to move rejected file to error archive: ", fileName);
        LogError("ARCHIVE_ERROR", order.msg_id, "Failed to move rejected JSON to " + errorDest, GetLastError());
    } else {
        Print("[ProcessFiles] Failed command archived to: ", errorDest);
    }
}

void ProcessFiles() {
    string inputPath = InputFolder + "\\";
    string archiveInputPath = ArchiveInputFolder + "\\";

    Print("[ProcessFiles] Checking folder: ", inputPath);

    string fileName;
    long handle = FileFindFirst(inputPath + "*.json", fileName);

    if (handle == INVALID_HANDLE) {
        Print("[ProcessFiles] No JSON files found in ", inputPath);
        return;
    }

    Print("[ProcessFiles] Found files, processing...");

    do {
        Print("[ProcessFiles] Processing file: ", fileName);
        string fullPath = inputPath + fileName;

        if (!FileIsExist(fullPath)) {
            Print("[ProcessFiles] File does not exist: ", fullPath);
            continue;
        }

        ClearProcessingError();
        OrderData order;
        bool success = false;

        if (ParseJSONFile(fullPath, order)) {
            Print("[ProcessFiles] Successfully parsed JSON, action: ", order.action);
            success = ProcessOrder(order);
            if (!success && LastProcessingError == "")
                SetProcessingError("ProcessOrder", "Command processing failed without a detailed error", 0);
        } else {
            Print("[ProcessFiles] Failed to parse JSON: ", fileName);
            if (LastProcessingError == "")
                SetProcessingError("ParseJSONFile", "JSON parsing/validation failed", 0);
        }

        if (success) {
            if (!MoveFile(fullPath, archiveInputPath + fileName)) {
                int err = GetLastError();
                Print("[ProcessFiles] Warning: command succeeded but failed to move file to success archive: ", fileName);
                LogError("ARCHIVE_SUCCESS", order.msg_id, "Command succeeded but JSON could not be archived", err);
            }
        } else {
            LogError(order.action == "" ? "PARSE" : order.action, order.msg_id, LastProcessingStage + ": " + LastProcessingError, LastProcessingErrorCode);
            ArchiveFailedInput(fullPath, fileName, order);
        }
    } while (FileFindNext(handle, fileName));

    FileFindClose(handle);
    Print("[ProcessFiles] Finished processing files");
}

//+------------------------------------------------------------------+
//| Parse JSON file and extract order data                           |
//+------------------------------------------------------------------+
bool ParseJSONFile(string filePath, OrderData &order) {
    int handle = FileOpen(filePath, FILE_READ | FILE_TXT | FILE_ANSI);
    if (handle == INVALID_HANDLE) {
        int err = GetLastError();
        Print("[ParseJSONFile] Error opening file: ", filePath, " | Error: ", err);
        SetProcessingError("ParseJSONFile", "Error opening file: " + filePath, err);
        return false;
    }
    
    string json = "";
    while (!FileIsEnding(handle)) {
        json += FileReadString(handle);
    }
    FileClose(handle);
    
    StringTrimLeft(json);
    StringTrimRight(json);
    
    order.action = ToUpper(ExtractStringValue(json, "action"));
    if (order.action == "") {
        Print("[ParseJSONFile] Missing field 'action'");
        SetProcessingError("ParseJSONFile", "Missing field 'action'", 0);
        return false;
    }
    
    order.msg_id = ExtractStringValue(json, "msg_id");
    if (order.msg_id == "") {
        Print("[ParseJSONFile] Missing field 'msg_id'");
        SetProcessingError("ParseJSONFile", "Missing field 'msg_id'", 0);
        return false;
    }
    
    if (order.action == "CREATE") {
        order.symbol = ExtractStringValue(json, "symbol");
        string typeStr = ToUpper(ExtractStringValue(json, "type"));
        string sideStr = ToUpper(ExtractStringValue(json, "side"));

        if (typeStr == "MARKET") {
            if (sideStr == "BUY") order.type = OP_BUY;
            else if (sideStr == "SELL") order.type = OP_SELL;
            else {
                Print("[ParseJSONFile] Invalid MARKET side: '", sideStr, "'");
                SetProcessingError("ParseJSONFile", "Invalid MARKET side: '" + sideStr + "'", 0);
                return false;
            }
        } else if (typeStr == "BUY") order.type = OP_BUY;
        else if (typeStr == "SELL") order.type = OP_SELL;
        else if (typeStr == "BUYLIMIT") order.type = OP_BUYLIMIT;
        else if (typeStr == "SELLLIMIT") order.type = OP_SELLLIMIT;
        else if (typeStr == "BUYSTOP") order.type = OP_BUYSTOP;
        else if (typeStr == "SELLSTOP") order.type = OP_SELLSTOP;
        else {
            Print("[ParseJSONFile] Invalid order type: '", typeStr, "'");
            SetProcessingError("ParseJSONFile", "Invalid order type: '" + typeStr + "'", 0);
            return false;
        }
        
        order.volume = ExtractDoubleValue(json, "volume");
        if (order.type == OP_BUY)
            order.price = MarketInfo(order.symbol, MODE_ASK);
        else if (order.type == OP_SELL)
            order.price = MarketInfo(order.symbol, MODE_BID);
        else
            order.price = ExtractDoubleValue(json, "price");
        order.sl = ExtractDoubleValue(json, "sl");
        order.tp = ExtractDoubleValue(json, "tp");

        // Optional split-strategy metadata. Extractors work for nested JSON too.
        order.strategy_role = ToUpper(ExtractStringValue(json, "strategy_role"));
        order.parent_msg_id = ExtractStringValue(json, "parent_msg_id");
        order.trigger_parent_leg = ExtractStringValue(json, "trigger_parent_leg");
        order.post_tp1_mode = ToUpper(ExtractStringValue(json, "mode"));
        order.post_tp1_offset_pips = ExtractDoubleValueSilent(json, "offset_pips", 0.0);
        order.post_tp1_pip_size = ExtractDoubleValueSilent(json, "pip_size", 0.0);
        order.post_tp1_trigger_price = ExtractDoubleValueSilent(json, "trigger_price", 0.0);
    } else if (order.action == "UPDATE" || order.action == "CANCEL" || order.action == "CLOSE") {
        order.ticket = ExtractIntValue(json, "ticket");
        if (order.ticket <= 0) {
            Print("[ParseJSONFile] Missing/invalid 'ticket' for action: ", order.action);
            SetProcessingError("ParseJSONFile", "Missing/invalid 'ticket' for action: " + order.action, 0);
            return false;
        }

        if (order.action == "UPDATE") {
            order.price = ExtractDoubleValue(json, "price");
            order.sl = ExtractDoubleValue(json, "sl");
            order.tp = ExtractDoubleValue(json, "tp");
        }
    } else {
        Print("[ParseJSONFile] Unsupported action: ", order.action);
        SetProcessingError("ParseJSONFile", "Unsupported action: " + order.action, 0);
        return false;
    }
    
    return true;
}

//+------------------------------------------------------------------+
//| Extract string value from JSON                                   |
//+------------------------------------------------------------------+
int SkipWhitespace(string text, int pos) {
    int len = StringLen(text);
    while (pos < len) {
        int c = StringGetCharacter(text, pos);
        if (c != ' ' && c != '\t' && c != '\r' && c != '\n') break;
        pos++;
    }
    return pos;
}

bool FindJsonValueStart(string json, string key, int &valueStart) {
    string token = "\"" + key + "\"";
    int keyPos = StringFind(json, token);
    if (keyPos == -1) return false;

    int pos = keyPos + StringLen(token);
    pos = SkipWhitespace(json, pos);

    if (pos >= StringLen(json) || StringGetCharacter(json, pos) != ':') return false;
    pos++;
    pos = SkipWhitespace(json, pos);

    if (pos >= StringLen(json)) return false;
    valueStart = pos;
    return true;
}

string ExtractStringValue(string json, string key) {
    int start = 0;
    if (!FindJsonValueStart(json, key, start)) return "";
    if (StringGetCharacter(json, start) != '"') return "";

    start++;
    int end = start;
    while (end < StringLen(json)) {
        int c = StringGetCharacter(json, end);
        if (c == '"' && StringGetCharacter(json, end - 1) != '\\') break;
        end++;
    }
    if (end >= StringLen(json)) return "";

    return StringSubstr(json, start, end - start);
}

//+------------------------------------------------------------------+
//| Extract double value from JSON                                   |
//+------------------------------------------------------------------+
double ExtractDoubleValue(string json, string key) {
    int start = 0;
    if (!FindJsonValueStart(json, key, start)) {
        Print("[ExtractDoubleValue] Key not found: ", key);
        return 0.0;
    }

    int end = start;

    if (StringGetCharacter(json, start) == '"') {
        start++;
        end = StringFind(json, "\"", start);
        if (end == -1) {
            Print("[ExtractDoubleValue] Closing quote not found for: ", key);
            return 0.0;
        }

        string value = StringSubstr(json, start, end - start);
        double result = StrToDouble(value);
        Print("[ExtractDoubleValue] Key: ", key, " Value (quoted): ", value, " Result: ", result);
        return result;
    }

    while (end < StringLen(json) &&
           (StringGetCharacter(json, end) == '.' ||
            StringGetCharacter(json, end) == '-' ||
            (StringGetCharacter(json, end) >= '0' && StringGetCharacter(json, end) <= '9'))) {
        end++;
    }

    string value = StringSubstr(json, start, end - start);
    double result = StrToDouble(value);
    Print("[ExtractDoubleValue] Key: ", key, " Value (numeric): ", value, " Result: ", result);
    return result;
}


// Extract an optional double without logging when the key is absent.
double ExtractDoubleValueSilent(string json, string key, double defaultValue) {
    int start = 0;
    if (!FindJsonValueStart(json, key, start)) return defaultValue;

    int end = start;
    if (StringGetCharacter(json, start) == '"') {
        start++;
        end = StringFind(json, "\"", start);
        if (end == -1) return defaultValue;
        return StrToDouble(StringSubstr(json, start, end - start));
    }

    while (end < StringLen(json) &&
           (StringGetCharacter(json, end) == '.' ||
            StringGetCharacter(json, end) == '-' ||
            StringGetCharacter(json, end) == '+' ||
            (StringGetCharacter(json, end) >= '0' && StringGetCharacter(json, end) <= '9') ||
            StringGetCharacter(json, end) == 'e' || StringGetCharacter(json, end) == 'E')) {
        end++;
    }
    if (end <= start) return defaultValue;
    return StrToDouble(StringSubstr(json, start, end - start));
}

//+------------------------------------------------------------------+
//| Extract int value from JSON                                      |
//+------------------------------------------------------------------+
int ExtractIntValue(string json, string key) {
    int start = 0;
    if (!FindJsonValueStart(json, key, start)) return 0;

    int end = start;
    if (StringGetCharacter(json, end) == '-') end++;
    while (end < StringLen(json) && (StringGetCharacter(json, end) >= '0' && StringGetCharacter(json, end) <= '9')) {
        end++;
    }
    string value = StringSubstr(json, start, end - start);
    return StrToInteger(value);
}

//+------------------------------------------------------------------+
//| Convert string to uppercase                                      |
//+------------------------------------------------------------------+
string ToUpper(string s) {
    string result = "";
    for (int i = 0; i < StringLen(s); i++) {
        int c = StringGetCharacter(s, i);
        if (c >= 'a' && c <= 'z') c -= 32;
        result += CharToString((uchar)c);
    }
    return result;
}

double NormalizePrice(string symbol, double price) {
    int digits = (int)MarketInfo(symbol, MODE_DIGITS);
    return NormalizeDouble(price, digits);
}

//+------------------------------------------------------------------+
//| Log errors to file                                               |
//+------------------------------------------------------------------+
void LogError(string action, string msg_id, string errorMsg, int errorCode) {
    string logPath = LogFilePath;
    datetime now = TimeCurrent();
    string timestamp = TimeToString(now, TIME_DATE) + " " + TimeToString(now, TIME_SECONDS);
    
    int handle = FileOpen(logPath, FILE_READ | FILE_WRITE | FILE_TXT | FILE_ANSI);
    if (handle == INVALID_HANDLE) {
        handle = FileOpen(logPath, FILE_WRITE | FILE_TXT | FILE_ANSI);
        if (handle == INVALID_HANDLE) {
            Print("[LogError] CRITICAL - Cannot create log file: ", logPath, " | Error: ", GetLastError());
            return;
        }
    } else {
        FileSeek(handle, 0, SEEK_END);
    }
    
    string logEntry = timestamp + " | ACTION: " + action + " | MSG_ID: " + msg_id + " | ERROR: " + errorMsg + " | CODE: " + IntegerToString(errorCode);
    FileWriteString(handle, logEntry + "\n");
    FileClose(handle);
    Print("[LogError] Logged error to file: ", logPath);
}

//+------------------------------------------------------------------+
//| Process the order based on action                                |
//+------------------------------------------------------------------+
bool ProcessOrder(OrderData &order) {
    if (order.action == "CREATE") return CreateOrder(order);
    if (order.action == "UPDATE") return UpdateOrder(order);
    if (order.action == "CANCEL") return CancelOrder(order);
    if (order.action == "CLOSE") return CloseOrder(order);

    SetProcessingError("ProcessOrder", "Unsupported action: " + order.action, 0);
    return false;
}

//+------------------------------------------------------------------+
//| Create a new order                                               |
//+------------------------------------------------------------------+
bool CreateOrder(OrderData &order) {
    Print("[CreateOrder] DEBUG - Symbol: ", order.symbol, " | Type: ", order.type);
    Print("[CreateOrder] DEBUG - Volume: ", order.volume, " | Price: ", order.price);
    Print("[CreateOrder] DEBUG - SL: ", order.sl, " | TP: ", order.tp);

    ResetLastError();
    if (!SymbolSelect(order.symbol, true)) {
        int errorCode = GetLastError();
        string msg = "Failed to select symbol: " + order.symbol;
        Print("[CreateOrder] ERROR - ", msg, " | Error: ", errorCode);
        LogError("CREATE", order.msg_id, msg, errorCode);
        SetProcessingError("CreateOrder", msg, errorCode);
        return false;
    }

    double requestPrice = order.price;
    if (order.type == OP_BUY) requestPrice = MarketInfo(order.symbol, MODE_ASK);
    else if (order.type == OP_SELL) requestPrice = MarketInfo(order.symbol, MODE_BID);

    double normalizedPrice = NormalizePrice(order.symbol, requestPrice);
    double normalizedSl = order.sl > 0.0 ? NormalizePrice(order.symbol, order.sl) : 0.0;
    double normalizedTp = order.tp > 0.0 ? NormalizePrice(order.symbol, order.tp) : 0.0;

    // Pre-flight validation for MARKET orders. Reject stale signals before OrderSend().
    // A BUY is stopped/closed against Bid; a SELL is stopped/closed against Ask,
    // so use those executable prices when validating provider SL/TP levels.
    if (order.type == OP_BUY || order.type == OP_SELL) {
        double bid = MarketInfo(order.symbol, MODE_BID);
        double ask = MarketInfo(order.symbol, MODE_ASK);
        double point = MarketInfo(order.symbol, MODE_POINT);
        int stopLevelPoints = (int)MarketInfo(order.symbol, MODE_STOPLEVEL);
        double minStopDistance = stopLevelPoints * point;
        double stopReferencePrice = (order.type == OP_BUY) ? bid : ask;

        Print("[CreateOrder] PREFLIGHT - Symbol: ", order.symbol,
              " | Side: ", (order.type == OP_BUY ? "BUY" : "SELL"),
              " | Bid: ", DoubleToString(bid, (int)MarketInfo(order.symbol, MODE_DIGITS)),
              " | Ask: ", DoubleToString(ask, (int)MarketInfo(order.symbol, MODE_DIGITS)),
              " | SL: ", DoubleToString(normalizedSl, (int)MarketInfo(order.symbol, MODE_DIGITS)),
              " | TP: ", DoubleToString(normalizedTp, (int)MarketInfo(order.symbol, MODE_DIGITS)),
              " | StopLevel(points): ", stopLevelPoints);

        string validationError = "";

        // Logical stale-signal checks. Zero means no SL/TP and is left untouched.
        if (order.type == OP_BUY) {
            if (normalizedSl > 0.0 && stopReferencePrice <= normalizedSl)
                validationError = "MARKET_ALREADY_PAST_SL: BUY Bid=" + DoubleToString(bid, (int)MarketInfo(order.symbol, MODE_DIGITS)) +
                                  " <= SL=" + DoubleToString(normalizedSl, (int)MarketInfo(order.symbol, MODE_DIGITS));
            else if (normalizedTp > 0.0 && stopReferencePrice >= normalizedTp)
                validationError = "MARKET_ALREADY_PAST_TP: BUY Bid=" + DoubleToString(bid, (int)MarketInfo(order.symbol, MODE_DIGITS)) +
                                  " >= TP=" + DoubleToString(normalizedTp, (int)MarketInfo(order.symbol, MODE_DIGITS));
        } else {
            if (normalizedSl > 0.0 && stopReferencePrice >= normalizedSl)
                validationError = "MARKET_ALREADY_PAST_SL: SELL Ask=" + DoubleToString(ask, (int)MarketInfo(order.symbol, MODE_DIGITS)) +
                                  " >= SL=" + DoubleToString(normalizedSl, (int)MarketInfo(order.symbol, MODE_DIGITS));
            else if (normalizedTp > 0.0 && stopReferencePrice <= normalizedTp)
                validationError = "MARKET_ALREADY_PAST_TP: SELL Ask=" + DoubleToString(ask, (int)MarketInfo(order.symbol, MODE_DIGITS)) +
                                  " <= TP=" + DoubleToString(normalizedTp, (int)MarketInfo(order.symbol, MODE_DIGITS));
        }

        // Broker minimum stop-distance checks. A reported StopLevel of 0 means there is
        // no fixed minimum to pre-check; the server may still enforce dynamic limits.
        if (validationError == "" && minStopDistance > 0.0) {
            if (order.type == OP_BUY) {
                if (normalizedSl > 0.0 && (bid - normalizedSl) < minStopDistance)
                    validationError = "SL_TOO_CLOSE: BUY Bid-SL=" + DoubleToString(bid - normalizedSl, (int)MarketInfo(order.symbol, MODE_DIGITS)) +
                                      " < minimum=" + DoubleToString(minStopDistance, (int)MarketInfo(order.symbol, MODE_DIGITS));
                else if (normalizedTp > 0.0 && (normalizedTp - bid) < minStopDistance)
                    validationError = "TP_TOO_CLOSE: BUY TP-Bid=" + DoubleToString(normalizedTp - bid, (int)MarketInfo(order.symbol, MODE_DIGITS)) +
                                      " < minimum=" + DoubleToString(minStopDistance, (int)MarketInfo(order.symbol, MODE_DIGITS));
            } else {
                if (normalizedSl > 0.0 && (normalizedSl - ask) < minStopDistance)
                    validationError = "SL_TOO_CLOSE: SELL SL-Ask=" + DoubleToString(normalizedSl - ask, (int)MarketInfo(order.symbol, MODE_DIGITS)) +
                                      " < minimum=" + DoubleToString(minStopDistance, (int)MarketInfo(order.symbol, MODE_DIGITS));
                else if (normalizedTp > 0.0 && (ask - normalizedTp) < minStopDistance)
                    validationError = "TP_TOO_CLOSE: SELL Ask-TP=" + DoubleToString(ask - normalizedTp, (int)MarketInfo(order.symbol, MODE_DIGITS)) +
                                      " < minimum=" + DoubleToString(minStopDistance, (int)MarketInfo(order.symbol, MODE_DIGITS));
            }
        }

        if (validationError != "") {
            Print("[CreateOrder] REJECTED - ", validationError);
            LogError("CREATE", order.msg_id, validationError, 0);
            SetProcessingError("CreateOrder.Preflight", validationError, 0);
            return false;
        }
    }

    string orderComment = "JSON Order";
    if (order.strategy_role != "") {
        orderComment = order.strategy_role + ":" + order.msg_id;
        if (StringLen(orderComment) > 31) orderComment = StringSubstr(orderComment, 0, 31);
    }

    ResetLastError();
    int ticket = OrderSend(order.symbol, order.type, order.volume, normalizedPrice, 3, normalizedSl, normalizedTp, orderComment, 0, 0, clrBlue);
    if (ticket < 0) {
        int errorCode = GetLastError();
        string msg = "OrderSend failed";
        Print("[CreateOrder] ERROR - OrderSend failed with error code: ", errorCode);
        LogError("CREATE", order.msg_id, msg, errorCode);
        SetProcessingError("CreateOrder", msg, errorCode);
        return false;
    }

    Print("[CreateOrder] SUCCESS - Order created with ticket: ", ticket);
    WriteOutputFile(order.msg_id, ticket);

    // Runner-registration failure must NOT classify CREATE as failed: the trade already exists,
    // and putting the JSON in the error archive could encourage a duplicate retry.
    if (order.strategy_role == "TP2" && order.post_tp1_mode == "BE_OFFSET" &&
        order.post_tp1_trigger_price > 0.0 && order.post_tp1_pip_size > 0.0) {
        RegisterRunnerProtection(ticket, order);
    }

    return true;
}


string RunnerGVPrefix(int runnerTicket) {
    return "JOM_RUN_" + IntegerToString(runnerTicket) + "_";
}

void RegisterRunnerProtection(int runnerTicket, OrderData &order) {
    if (order.post_tp1_trigger_price <= 0.0) {
        Print("[Runner] WARNING - Missing TP1 trigger price for TP2 ticket ", runnerTicket);
        LogError("RUNNER_REGISTER", order.msg_id, "Missing trigger_price for TP2 runner", 0);
        return;
    }

    string prefix = RunnerGVPrefix(runnerTicket);
    GlobalVariableSet(prefix + "TRIGGERPX", order.post_tp1_trigger_price);
    GlobalVariableSet(prefix + "OFFSET", order.post_tp1_offset_pips);
    GlobalVariableSet(prefix + "PIPSIZE", order.post_tp1_pip_size);
    GlobalVariableSet(prefix + "DONE", 0.0);
    GlobalVariablesFlush();

    Print("[Runner] Registered TP2 ticket ", runnerTicket,
          " | TP1 trigger=", order.post_tp1_trigger_price,
          " | offset=", order.post_tp1_offset_pips,
          " pips | pip_size=", order.post_tp1_pip_size);
}

bool RunnerTriggerReached(int runnerTicket, double triggerPrice) {
    if (!OrderSelect(runnerTicket, SELECT_BY_TICKET, MODE_TRADES)) return false;
    int type = OrderType();
    string symbol = OrderSymbol();

    // For a BUY, TP is executed on Bid. For a SELL, TP is executed on Ask.
    double executablePrice = (type == OP_BUY) ? MarketInfo(symbol, MODE_BID) : MarketInfo(symbol, MODE_ASK);
    if (type == OP_BUY) return executablePrice >= triggerPrice;
    if (type == OP_SELL) return executablePrice <= triggerPrice;
    return false;
}

bool ApplyRunnerProtection(int runnerTicket, double offsetPips, double pipSize) {
    if (!OrderSelect(runnerTicket, SELECT_BY_TICKET, MODE_TRADES)) return false;
    int type = OrderType();
    if (type != OP_BUY && type != OP_SELL) return false;

    string symbol = OrderSymbol();
    double openPrice = OrderOpenPrice();
    double requestedSL = 0.0;
    if (type == OP_BUY) requestedSL = openPrice - offsetPips * pipSize;
    else requestedSL = openPrice + offsetPips * pipSize;
    requestedSL = NormalizePrice(symbol, requestedSL);

    // Never make an existing stop worse.
    double currentSL = OrderStopLoss();
    if (type == OP_BUY && currentSL > 0.0 && currentSL >= requestedSL) return true;
    if (type == OP_SELL && currentSL > 0.0 && currentSL <= requestedSL) return true;

    // Respect broker stop-level restrictions. If the target SL cannot be placed
    // at this instant, leave DONE=false so the EA retries on the next tick.
    double point = MarketInfo(symbol, MODE_POINT);
    double minStopDistance = MarketInfo(symbol, MODE_STOPLEVEL) * point;
    RefreshRates();
    double marketPrice = (type == OP_BUY) ? MarketInfo(symbol, MODE_BID) : MarketInfo(symbol, MODE_ASK);
    if (type == OP_BUY && requestedSL > marketPrice - minStopDistance) return false;
    if (type == OP_SELL && requestedSL < marketPrice + minStopDistance) return false;

    bool ok = OrderModify(runnerTicket, OrderOpenPrice(), requestedSL, OrderTakeProfit(), 0, clrGreen);
    if (!ok) {
        int errorCode = GetLastError();
        LogError("RUNNER_BE_OFFSET", IntegerToString(runnerTicket), "Failed to move runner SL", errorCode);
        return false;
    }

    Print("[Runner] SUCCESS - TP2 ticket ", runnerTicket,
          " SL moved to ", requestedSL,
          " (entry offset ", offsetPips, " pips)");
    return true;
}

void ClearRunnerProtection(int runnerTicket) {
    string prefix = RunnerGVPrefix(runnerTicket);
    GlobalVariableDel(prefix + "TRIGGERPX");
    GlobalVariableDel(prefix + "OFFSET");
    GlobalVariableDel(prefix + "PIPSIZE");
    GlobalVariableDel(prefix + "DONE");
}

void ManageRunnerStops() {
    for (int pos = OrdersTotal() - 1; pos >= 0; pos--) {
        if (!OrderSelect(pos, SELECT_BY_POS, MODE_TRADES)) continue;
        int runnerTicket = OrderTicket();
        string prefix = RunnerGVPrefix(runnerTicket);
        if (!GlobalVariableCheck(prefix + "TRIGGERPX")) continue;
        if (GlobalVariableCheck(prefix + "DONE") && GlobalVariableGet(prefix + "DONE") > 0.5) continue;

        double triggerPrice = GlobalVariableGet(prefix + "TRIGGERPX");
        double offsetPips = GlobalVariableGet(prefix + "OFFSET");
        double pipSize = GlobalVariableGet(prefix + "PIPSIZE");

        if (!RunnerTriggerReached(runnerTicket, triggerPrice)) continue;
        if (ApplyRunnerProtection(runnerTicket, offsetPips, pipSize)) {
            GlobalVariableSet(prefix + "DONE", 1.0);
            GlobalVariablesFlush();
        }
    }

    // Clean metadata belonging to runner tickets that are no longer open.
    int totalGV = GlobalVariablesTotal();
    for (int i = totalGV - 1; i >= 0; i--) {
        string name = GlobalVariableName(i);
        if (StringFind(name, "JOM_RUN_") != 0 || StringFind(name, "_TRIGGERPX") == -1) continue;

        int separator = StringFind(name, "_", 8);
        if (separator < 0) continue;
        string ticketText = StringSubstr(name, 8, separator - 8);
        int ticket = StrToInteger(ticketText);
        if (ticket <= 0) continue;
        if (!OrderSelect(ticket, SELECT_BY_TICKET, MODE_TRADES)) ClearRunnerProtection(ticket);
    }
}

bool UpdateOpenOrderSLTP(OrderData &order) {
    ResetLastError();
    if (!OrderSelect(order.ticket, SELECT_BY_TICKET)) {
        int errorCode = GetLastError();
        string msg = "Failed to select ticket: " + IntegerToString(order.ticket);
        LogError("UPDATE", order.msg_id, msg, errorCode);
        SetProcessingError("UpdateOpenOrderSLTP", msg, errorCode);
        return false;
    }

    int type = OrderType();
    if (type > OP_SELL) {
        string msg = "Selected order is not an open position, ticket: " + IntegerToString(order.ticket);
        LogError("UPDATE", order.msg_id, msg, 0);
        SetProcessingError("UpdateOpenOrderSLTP", msg, 0);
        return false;
    }

    string symbol = OrderSymbol();
    double price = OrderOpenPrice();
    double sl = order.sl > 0.0 ? NormalizePrice(symbol, order.sl) : 0.0;
    double tp = order.tp > 0.0 ? NormalizePrice(symbol, order.tp) : 0.0;

    ResetLastError();
    if (!OrderModify(order.ticket, NormalizePrice(symbol, price), sl, tp, 0, clrGreen)) {
        int errorCode = GetLastError();
        string msg = "OrderModify failed for open position, ticket: " + IntegerToString(order.ticket);
        LogError("UPDATE", order.msg_id, msg, errorCode);
        SetProcessingError("UpdateOpenOrderSLTP", msg, errorCode);
        return false;
    }
    return true;
}

bool UpdatePendingOrder(OrderData &order) {
    ResetLastError();
    if (!OrderSelect(order.ticket, SELECT_BY_TICKET)) {
        int errorCode = GetLastError();
        string msg = "Failed to select ticket: " + IntegerToString(order.ticket);
        LogError("UPDATE", order.msg_id, msg, errorCode);
        SetProcessingError("UpdatePendingOrder", msg, errorCode);
        return false;
    }

    int type = OrderType();
    if (type <= OP_SELL) {
        string msg = "Selected order is not a pending order, ticket: " + IntegerToString(order.ticket);
        LogError("UPDATE", order.msg_id, msg, 0);
        SetProcessingError("UpdatePendingOrder", msg, 0);
        return false;
    }

    string symbol = OrderSymbol();
    double currentPrice = OrderOpenPrice();
    double newPrice = order.price > 0.0 ? order.price : currentPrice;
    double sl = order.sl > 0.0 ? NormalizePrice(symbol, order.sl) : 0.0;
    double tp = order.tp > 0.0 ? NormalizePrice(symbol, order.tp) : 0.0;

    ResetLastError();
    if (!OrderModify(order.ticket, NormalizePrice(symbol, newPrice), sl, tp, OrderExpiration(), clrGreen)) {
        int errorCode = GetLastError();
        string msg = "OrderModify failed for pending order, ticket: " + IntegerToString(order.ticket);
        LogError("UPDATE", order.msg_id, msg, errorCode);
        SetProcessingError("UpdatePendingOrder", msg, errorCode);
        return false;
    }
    return true;
}

//+------------------------------------------------------------------+
//| Update an existing order                                         |
//+------------------------------------------------------------------+
bool UpdateOrder(OrderData &order) {
    Print("[UpdateOrder] DEBUG - Ticket: ", order.ticket, " | Price: ", order.price, " | SL: ", order.sl, " | TP: ", order.tp);

    ResetLastError();
    if (!OrderSelect(order.ticket, SELECT_BY_TICKET)) {
        int errorCode = GetLastError();
        string msg = "Ticket not found: " + IntegerToString(order.ticket);
        Print("[UpdateOrder] ERROR - ", msg);
        LogError("UPDATE", order.msg_id, msg, errorCode);
        SetProcessingError("UpdateOrder", msg, errorCode);
        return false;
    }

    if (OrderType() <= OP_SELL) {
        if (UpdateOpenOrderSLTP(order)) {
            Print("[UpdateOrder] SUCCESS - Position updated: ", order.ticket);
            return true;
        }
        Print("[UpdateOrder] ERROR - Failed to update position: ", order.ticket);
        if (LastProcessingError == "")
            SetProcessingError("UpdateOrder", "Failed to update position: " + IntegerToString(order.ticket), 0);
        return false;
    }

    if (UpdatePendingOrder(order)) {
        Print("[UpdateOrder] SUCCESS - Pending order updated: ", order.ticket);
        return true;
    }

    Print("[UpdateOrder] ERROR - Failed to update pending order: ", order.ticket);
    if (LastProcessingError == "")
        SetProcessingError("UpdateOrder", "Failed to update pending order: " + IntegerToString(order.ticket), 0);
    return false;
}

//+------------------------------------------------------------------+
//| Cancel (close/delete) an existing order                          |
//+------------------------------------------------------------------+
bool CancelOrder(OrderData &order) {
    Print("[CancelOrder] DEBUG - Ticket: ", order.ticket);
    ResetLastError();
    if (!OrderSelect(order.ticket, SELECT_BY_TICKET)) {
        int errorCode = GetLastError();
        string msg = "Order not found, ticket: " + IntegerToString(order.ticket);
        Print("[CancelOrder] ERROR - ", msg);
        LogError("CANCEL", order.msg_id, msg, errorCode);
        SetProcessingError("CancelOrder", msg, errorCode);
        return false;
    }

    bool result;
    if (OrderType() <= OP_SELL) {
        Print("[CancelOrder] Closing open order");
        ResetLastError();
        result = OrderClose(order.ticket, OrderLots(), OrderClosePrice(), 3, clrRed);
        if (!result) {
            int errorCode = GetLastError();
            string msg = "OrderClose failed, ticket: " + IntegerToString(order.ticket);
            Print("[CancelOrder] ERROR - OrderClose failed with error: ", errorCode);
            LogError("CANCEL", order.msg_id, msg, errorCode);
            SetProcessingError("CancelOrder", msg, errorCode);
            return false;
        }
    } else {
        Print("[CancelOrder] Deleting pending order");
        ResetLastError();
        result = OrderDelete(order.ticket);
        if (!result) {
            int errorCode = GetLastError();
            string msg = "OrderDelete failed, ticket: " + IntegerToString(order.ticket);
            Print("[CancelOrder] ERROR - OrderDelete failed with error: ", errorCode);
            LogError("CANCEL", order.msg_id, msg, errorCode);
            SetProcessingError("CancelOrder", msg, errorCode);
            return false;
        }
    }

    Print("[CancelOrder] SUCCESS - Order cancelled: ", order.ticket);
    return true;
}

//+------------------------------------------------------------------+
//| Close an open position                                           |
//+------------------------------------------------------------------+
bool CloseOrder(OrderData &order) {
    Print("[CloseOrder] DEBUG - Ticket: ", order.ticket);
    ResetLastError();
    if (!OrderSelect(order.ticket, SELECT_BY_TICKET)) {
        int errorCode = GetLastError();
        string msg = "Order not found, ticket: " + IntegerToString(order.ticket);
        Print("[CloseOrder] ERROR - ", msg);
        LogError("CLOSE", order.msg_id, msg, errorCode);
        SetProcessingError("CloseOrder", msg, errorCode);
        return false;
    }

    if (OrderType() > OP_SELL) {
        string msg = "Cannot close pending order, use CANCEL instead. Ticket: " + IntegerToString(order.ticket);
        Print("[CloseOrder] ERROR - ", msg);
        LogError("CLOSE", order.msg_id, msg, 0);
        SetProcessingError("CloseOrder", msg, 0);
        return false;
    }

    ResetLastError();
    bool result = OrderClose(order.ticket, OrderLots(), OrderClosePrice(), 3, clrOrange);
    if (!result) {
        int errorCode = GetLastError();
        string msg = "OrderClose failed, ticket: " + IntegerToString(order.ticket);
        Print("[CloseOrder] ERROR - OrderClose failed with error: ", errorCode);
        LogError("CLOSE", order.msg_id, msg, errorCode);
        SetProcessingError("CloseOrder", msg, errorCode);
        return false;
    }

    Print("[CloseOrder] SUCCESS - Order closed: ", order.ticket);
    return true;
}

bool MoveFile(string source, string dest) {
    // Try FileClose first to ensure file isn't locked
    if (FileIsExist(dest)) {
        Print("[MoveFile] Destination already exists, deleting: ", dest);
        if (!FileDelete(dest)) {
            Print("[MoveFile] Failed to delete destination file");
            return false;
        }
    }
    
    // MQL4 has limited file operations - try reading and writing
    // This is a workaround since FileMove doesn't exist
    int readHandle = FileOpen(source, FILE_READ | FILE_BIN);
    if (readHandle == INVALID_HANDLE) {
        Print("[MoveFile] Cannot open source for reading: ", source);
        return false;
    }
    
    uint fileSize = (uint)FileSize(readHandle);
    if (fileSize <= 0) {
        FileClose(readHandle);
        Print("[MoveFile] Invalid file size");
        return false;
    }
    
    uchar buffer[];
    ArrayResize(buffer, fileSize);
    uint bytesRead = FileReadArray(readHandle, buffer, 0, fileSize);
    FileClose(readHandle);
    
    if (bytesRead != fileSize) {
        Print("[MoveFile] Failed to read entire file");
        return false;
    }
    
    int writeHandle = FileOpen(dest, FILE_WRITE | FILE_BIN);
    if (writeHandle == INVALID_HANDLE) {
        Print("[MoveFile] Cannot open destination for writing: ", dest);
        return false;
    }
    
    uint bytesWritten = FileWriteArray(writeHandle, buffer, 0, fileSize);
    FileClose(writeHandle);
    
    if (bytesWritten != fileSize) {
        Print("[MoveFile] Failed to write entire file");
        return false;
    }
    
    if (!FileDelete(source)) {
        Print("[MoveFile] File copied but failed to delete source: ", source);
        return false;
    }
    
    Print("[MoveFile] Successfully moved: ", source, " -> ", dest);
    return true;
}

//+------------------------------------------------------------------+
//| Write output file with msg_id and ticket                         |
//+------------------------------------------------------------------+
void WriteOutputFile(string msg_id, int ticket) {
    // MQL4 FileOpen uses paths RELATIVE to MQL4\Files\
    // Do NOT use absolute paths like TerminalInfoString(TERMINAL_DATA_PATH)
    string outputPath = OutputFolder + "\\" + msg_id + ".txt";
    
    Print("[WriteOutputFile] DEBUG - Attempting to write to: ", outputPath);
    
    int handle = FileOpen(outputPath, FILE_WRITE | FILE_TXT);
    if (handle != INVALID_HANDLE) {
        FileWriteString(handle, IntegerToString(ticket));
        FileClose(handle);
        Print("[WriteOutputFile] SUCCESS - Output file written: ", outputPath);
    } else {
        Print("[WriteOutputFile] ERROR - Failed to open file: ", outputPath, " | Error: ", GetLastError());
    }
}

//+------------------------------------------------------------------+
//| Import DLL for ShellExecute                                       |
//+------------------------------------------------------------------+
#import "shell32.dll"
int ShellExecuteW(int hwnd, string lpOperation, string lpFile, string lpParameters, string lpDirectory, int nShowCmd);
#import

