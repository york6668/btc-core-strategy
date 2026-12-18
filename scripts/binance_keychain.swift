// macOS host only. The Keychain item, credentials, signed URLs and raw responses
// stay inside this executable. Its parent receives a scoped receipt over a pipe.
import AppKit
import CryptoKit
import Security

typealias Object = [String: Any]

struct Failure: Error {
    let code: String
    init(_ code: String) { self.code = code }
}

func check(_ condition: Bool, _ code: String = "INVALID_RESPONSE") throws {
    if !condition { throw Failure(code) }
}

func matches(_ string: String, _ pattern: String) -> Bool {
    return string.range(of: pattern, options: .regularExpression) != nil
}

struct Credentials: Codable {
    let key: String
    let secret: String

    func validate() throws {
        for value in [key, secret] {
            try check(matches(value, #"^[a-zA-Z0-9_+=/-]{16,256}$"#), "INVALID_CREDENTIAL")
        }
    }
}

enum Vault {
    static var item: Object {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "btc-core.binance.read-only.v1",
         kSecAttrAccount as String: "main-futures", kSecAttrSynchronizable as String: false]
    }

    static func load(interactive: Bool = false) throws -> Credentials {
        // Only the local user's explicit reader upgrade may show the macOS access dialog.
        // Status checks and all portfolio reads remain noninteractive.
        try check(SecKeychainSetUserInteractionAllowed(interactive) == errSecSuccess, "KEYCHAIN_UNAVAILABLE")
        var query = item
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        query[kSecReturnData as String] = true
        var value: CFTypeRef?
        let code = SecItemCopyMatching(query as CFDictionary, &value)
        if code == errSecUserCanceled { throw Failure("CANCELLED") }
        if code == errSecItemNotFound { throw Failure("NOT_CONFIGURED") }
        guard code == errSecSuccess, let data = value as? Data else { throw Failure("KEYCHAIN_LOCKED") }
        let result = try JSONDecoder().decode(Credentials.self, from: data)
        try result.validate()
        return result
    }

    static func save(_ credentials: Credentials) throws {
        var attributes = item
        let data = try JSONEncoder().encode(credentials)
        attributes[kSecAttrLabel as String] = "币安主账户合约只读查询"
        attributes[kSecValueData as String] = data
        var status = SecItemAdd(attributes as CFDictionary, nil)
        if status == errSecDuplicateItem {
            status = SecItemUpdate(item as CFDictionary, [kSecValueData as String: data] as CFDictionary)
        }
        try check(status == errSecSuccess, "KEYCHAIN_WRITE_FAILED")
    }
}

func secureEntry() throws -> Credentials {
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let menu = NSMenu()
    let edit = menu.addItem(withTitle: "编辑", action: nil, keyEquivalent: "")
    let actions = NSMenu(title: "编辑")
    actions.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
    actions.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
    edit.submenu = actions
    app.mainMenu = menu
    let alert = NSAlert()
    alert.messageText = "设置币安主账户只读查询"
    alert.informativeText = "请使用主账户只读 HMAC 密钥。先向币安核验权限和账户，并将本次合约资料和交易机器人钱包明细同步到本机 Docker。核验通过后才保存或更新本机登录钥匙串。原交易任务每轮可读取合约仓位、委托、成交和机器人持仓。"
    let stack = NSStackView()
    stack.orientation = .vertical
    stack.alignment = .leading
    stack.spacing = 7
    var fields: [NSSecureTextField] = []
    for title in ["API Key", "Secret Key"] {
        let field = NSSecureTextField()
        field.widthAnchor.constraint(equalToConstant: 390).isActive = true
        field.setAccessibilityLabel(title)
        stack.addArrangedSubview(NSTextField(labelWithString: title))
        stack.addArrangedSubview(field)
        fields.append(field)
    }
    stack.frame.size = stack.fittingSize
    alert.accessoryView = stack
    alert.addButton(withTitle: "核验并保存")
    alert.addButton(withTitle: "取消")
    alert.window.sharingType = .none
    alert.window.initialFirstResponder = fields[0]
    fields[0].nextKeyView = fields[1]
    app.activate(ignoringOtherApps: true)
    defer { fields.forEach { $0.stringValue = "" } }
    try check(alert.runModal() == .alertFirstButtonReturn, "CANCELLED")
    let values = fields.map { $0.stringValue.trimmingCharacters(in: .whitespacesAndNewlines) }
    let credentials = Credentials(key: values[0], secret: values[1])
    try credentials.validate()
    return credentials
}

final class SameEndpoint: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

func now() -> Int64 { Int64(Date().timeIntervalSince1970 * 1000) }
func hex<D: Sequence>(_ bytes: D) -> String where D.Element == UInt8 {
    bytes.map { String(format: "%02x", $0) }.joined()
}

enum Product: String, CaseIterable {
    case usdm = "USD-M", coinm = "COIN-M"
    var prefix: String { self == .usdm ? "https://fapi.binance.com/fapi/" : "https://dapi.binance.com/dapi/" }
    var symbol: String { self == .usdm ? "BTCUSDT" : "BTCUSD_PERP" }
}

enum Scope: String {
    case positions, open, conditional, orders, trades
    var columns: Set<String> {
        let common = ["symbol", "positionSide"]
        switch self {
        case .positions: return Set(common + ["positionAmt", "entryPrice", "updateTime"])
        case .open, .orders:
            return Set(common + ["orderId", "side", "type", "status", "origQty", "executedQty", "price",
                                  "stopPrice", "reduceOnly", "closePosition", "time", "updateTime"])
        case .conditional:
            return Set(common + ["algoId", "side", "orderType", "algoStatus", "quantity", "price",
                                  "triggerPrice", "reduceOnly", "closePosition", "createTime", "updateTime"])
        case .trades:
            return Set(common + ["id", "orderId", "side", "price", "qty", "time",
                                  "commission", "commissionAsset", "realizedPnl"])
        }
    }
}

// Do not apply URL rewriting or automatic retries to authenticated requests.
final class Reader {
    private let credentials: Credentials
    private let session: URLSession
    private var unavailable: [String: String] = [:]
    private var remaining = 1024 * 1024

    init(_ credentials: Credentials) {
        self.credentials = credentials
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.timeoutIntervalForRequest = 4
        config.timeoutIntervalForResource = 5
        session = URLSession(configuration: config, delegate: SameEndpoint(), delegateQueue: nil)
    }

    private final class Reply: @unchecked Sendable {
        var bytes: Data?
        var status: Int?
    }

    private func get(_ endpoint: String, _ params: String = "") throws -> Any {
        let query = params + "recvWindow=5000&timestamp=\(now())"
        let key = SymmetricKey(data: Data(credentials.secret.utf8))
        let mac = hex(HMAC<SHA256>.authenticationCode(for: Data(query.utf8), using: key))
        guard let url = URL(string: endpoint + "?" + query + "&signature=" + mac),
              url.scheme == "https", let host = url.host,
              ["api.binance.com", "fapi.binance.com", "dapi.binance.com"].contains(host)
        else { throw Failure("READ_FAILED") }
        if let issue = unavailable[host] { throw Failure(issue) }
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.setValue(credentials.key, forHTTPHeaderField: "X-MBX-APIKEY")
        let signal = DispatchSemaphore(value: 0)
        let reply = Reply()
        let task = session.dataTask(with: request) { data, response, error in
            defer { signal.signal() }
            if error == nil {
                reply.bytes = data
                reply.status = (response as? HTTPURLResponse)?.statusCode
            }
        }
        task.resume()
        if signal.wait(timeout: .now() + 6) != .success {
            task.cancel()
            throw Failure("READ_FAILED")
        }
        guard let data = reply.bytes, let status = reply.status else { throw Failure("READ_FAILED") }
        if [403, 418, 429, 451].contains(status) {
            unavailable[host] = "HTTP_\(status)"
            throw Failure("HTTP_\(status)")
        }
        try check(data.count <= 4 * 1024 * 1024, "SIZE_LIMIT")
        guard let value = try? JSONSerialization.jsonObject(with: data) else { throw Failure("INVALID_RESPONSE") }
        if let code = (value as? Object)?["code"] as? Int, (-999999 ... -1).contains(code) {
            throw Failure("BINANCE_\(code)")
        }
        try check(status == 200, "HTTP_\(status)")
        return value
    }

    private func account() throws -> String {
        guard let flags = try get("https://api.binance.com/sapi/v1/account/apiRestrictions") as? Object
        else { throw Failure("READ_ONLY_NOT_VERIFIED") }
        let required = ["enableWithdrawals", "enableInternalTransfer", "enableMargin", "enableFutures",
                        "permitsUniversalTransfer", "enableVanillaOptions", "enableSpotAndMarginTrading"]
        func flag(_ name: String, _ expected: Bool) -> Bool {
            guard let n = flags[name] as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() else { return false }
            return n.boolValue == expected
        }
        try check(flag("enableReading", true) && required.allSatisfy { flag($0, false) }, "READ_ONLY_NOT_VERIFIED")
        for name in flags.keys where name.lowercased().hasPrefix("enable") || name.lowercased().hasPrefix("permits") {
            if !["enableReading", "enableFixReadOnly"].contains(name) {
                try check(flag(name, false), "READ_ONLY_NOT_VERIFIED")
            }
        }
        guard let raw = try get("https://api.binance.com/api/v3/account", "omitZeroBalances=true&") as? Object,
              let uid = raw["uid"], CFGetTypeID(uid as CFTypeRef) != CFBooleanGetTypeID(),
              matches(String(describing: uid), "^[1-9][0-9]{0,23}$")
        else { throw Failure("IDENTITY_UNAVAILABLE") }
        return hex(SHA256.hash(data: Data("binance-main:\(uid)".utf8)))
    }

    private func read(_ product: Product, _ scope: Scope, window: (Int64,Int64)? = nil) -> Object {
        let start = now()
        let path: String
        switch scope {
        case .positions: path = (product == .usdm ? "v3/" : "v1/") + "positionRisk"
        case .open: path = "v1/openOrders"
        case .conditional: path = "v1/openAlgoOrders"
        case .orders: path = "v1/allOrders"
        case .trades: path = "v1/userTrades"
        }
        let limit = product == .coinm && scope == .orders ? 100 : 1000
        var params = ""
        if let (from, to) = window {
            params = "symbol=\(product.symbol)&startTime=\(from)&endTime=\(to-1)&limit=\(limit)&"
        }
        do {
            guard let rows = try get(product.prefix + path, params) as? [Object] else {
                throw Failure("INVALID_RESPONSE")
            }
            let received = now()
            let keys = scope.columns
            var selected: [Object] = []
            for row in rows {
                guard let symbol = row["symbol"] as? String, window == nil || symbol == product.symbol
                else { throw Failure("INVALID_RESPONSE") }
                if scope == .positions {
                    guard let amount = row["positionAmt"] as? String, matches(amount, #"^-?[0-9]+(\.[0-9]+)?$"#)
                    else { throw Failure("INVALID_RESPONSE") }
                    if matches(amount, #"^-?0+(\.0+)?$"#) { continue }
                }
                selected.append(row.filter { keys.contains($0.key) })
            }
            let size = try JSONSerialization.data(withJSONObject: selected).count
            try check(size <= remaining, "SIZE_LIMIT")
            remaining -= size
            var result: Object = ["request_ms": start, "as_of_ms": received, "rows": selected]
            if window != nil && rows.count >= limit { result["truncated"] = true }
            return result
        } catch {
            return ["request_ms": start, "as_of_ms": now(), "gap": (error as? Failure)?.code ?? "INVALID_RESPONSE"]
        }
    }

    private func tradingBots() -> Object {
        let start = now()
        do {
            let response = try get("https://api.binance.com/sapi/v1/asset/wallet/balance",
                                   "quoteAsset=BTC&needBalanceDetail=true&")
            guard let wallets = response as? [Object] else { throw Failure("INVALID_RESPONSE") }
            let bots = wallets.filter { $0["walletName"] as? String == "Trading Bots" }
            guard bots.count == 1, let wallet = bots.first else { throw Failure("BOT_WALLET_MISSING") }
            guard let balances = wallet["assetBalances"] as? [Object] else { throw Failure("BOT_DETAIL_MISSING") }
            let columns: Set<String> = ["asset", "free", "locked", "freeze", "withdrawing", "btcValuation"]
            let rows = balances.map { row in row.filter { columns.contains($0.key) } }
            let size = try JSONSerialization.data(withJSONObject: rows).count
            try check(size <= remaining, "SIZE_LIMIT")
            var view = wallet.filter { ["walletName","activate","balance"].contains($0.key) }
            view["assetBalances"] = rows
            return ["request_ms": start, "as_of_ms": now(), "wallet": view]
        } catch {
            return ["request_ms": start, "as_of_ms": now(), "gap": (error as? Failure)?.code ?? "INVALID_RESPONSE"]
        }
    }

    func collect() throws -> Object {
        defer { session.invalidateAndCancel() }
        let identity = try account()
        // Confirm the pre-existing main-account binding before querying any derivatives data.
        try send(["verify": identity])
        try check(readLine() == "MATCH", "ACCOUNT_MISMATCH")
        let start = now()
        var products: [String: Object] = [:]
        for p in Product.allCases { products[p.rawValue] = ["positions": read(p, .positions)] }
        for p in Product.allCases {
            products[p.rawValue]?["open"] = read(p, .open)
            products[p.rawValue]?["conditional"] = read(p, .conditional)
        }
        let week: Int64 = 7 * 86400000
        let until = now()
        for p in Product.allCases {
            var history: [Object] = []
            for end in [until, until - week] {
                let range = (end - week, end)
                history.append(["symbol": p.symbol, "start_ms": range.0, "end_ms": range.1,
                                "trades": read(p, .trades, window: range), "orders": read(p, .orders, window: range)])
            }
            products[p.rawValue]?["history"] = history
        }
        let endIdentity = try account()
        try check(identity == endIdentity, "IDENTITY_CHANGED")
        // Isolate an unavailable Wallet endpoint from the already verified futures read.
        var bots = tradingBots()
        if bots["wallet"] != nil {
            do {
                let after = try account()
                try check(identity == after, "IDENTITY_CHANGED")
            } catch {
                bots = ["request_ms": bots["request_ms"]!, "as_of_ms": now(),
                        "gap": (error as? Failure)?.code ?? "IDENTITY_UNAVAILABLE"]
            }
        }
        return ["schema": "binance-keychain-portfolio-v2", "account": identity, "trading_bots": bots,
                "products": products, "started_ms": start, "completed_ms": now()]
    }
}

func send(_ result: Object) throws {
    var data = try JSONSerialization.data(withJSONObject: result)
    data.append(10)
    try FileHandle.standardOutput.write(contentsOf: data)
}

func main() throws {
    try check(CommandLine.arguments.count == 2 && isatty(STDOUT_FILENO) == 0, "HOST_REQUIRED")
    let mode = CommandLine.arguments[1]
    try check(["--status", "--collect", "--setup", "--authorize-reader"].contains(mode), "HOST_REQUIRED")
    let credentials = try mode == "--setup" ? secureEntry() : Vault.load(interactive: mode == "--authorize-reader")
    if mode == "--status" || mode == "--authorize-reader" {
        try send(["status": "AVAILABLE"])
        return
    }
    let receipt = try Reader(credentials).collect()
    try send(["body": receipt])
    if mode == "--setup" {
        try check(readLine() == "ACCEPTED", "NOT_SAVED")
        try Vault.save(credentials)
        try send(["status": "SAVED"])
    }
}

do { try main() } catch {
    try? send(["error": (error as? Failure)?.code ?? "READ_FAILED"])
    exit(1)
}
