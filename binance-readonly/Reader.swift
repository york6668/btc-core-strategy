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
    return string.range(of: pattern, options: .regularExpression) == (string.startIndex..<string.endIndex)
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
        // The pre-existing login keychain is file-based. Keep its interaction
        // gate process-local. Only an explicit owner upgrade can display UI.
        try check(SecKeychainSetUserInteractionAllowed(interactive) == errSecSuccess, "KEYCHAIN_UNAVAILABLE")
        var query = item
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        query[kSecReturnData as String] = true
        var value: CFTypeRef?
        let code = SecItemCopyMatching(query as CFDictionary, &value)
        if code == errSecUserCanceled { throw Failure("CANCELLED") }
        if code == errSecItemNotFound { throw Failure("NOT_CONFIGURED") }
        if code == errSecInteractionNotAllowed { throw Failure("READER_ACCESS_REQUIRED") }
        guard code == errSecSuccess, let data = value as? Data else { throw Failure("KEYCHAIN_UNAVAILABLE") }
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

// The executable owns the credential and network policy. A release supplies an
// installed, content-addressed list of GETs. No request URL, signing input,
// executable extension, arbitrary parameter or header is accepted over stdin.
struct Query: Decodable {
    let name: String
    let path: String
    let columns: String
    let symbol: String?
    let weeklyLimit: Int?
    let wallet: String?
    let symbols: [String]?
    let days: Int?
    var isEarn: Bool { path.hasPrefix("/sapi/v1/simple-earn/") }
    var isSpot: Bool { path == "/api/v3/account" }
    var isEquityInfo: Bool { path == "/sapi/v1/equity/market/exchangeInfo" }

    var host: String {
        if path.hasPrefix("/fapi/") { return "fapi.binance.com" }
        if path.hasPrefix("/dapi/") { return "dapi.binance.com" }
        return "api.binance.com"
    }

    var isWallet: Bool { path.hasSuffix("/asset/wallet/balance") }
    var isFee: Bool { path.hasSuffix("/account/commission") }

    func validate() throws {
        if isEquityInfo {
            guard let ticker = symbol, matches(ticker, #"^[A-Z][A-Z0-9.-]{0,15}$"#),
                  name == "equity." + ticker, wallet == nil, symbols == nil,
                  days == nil, weeklyLimit == nil else { throw Failure("INVALID_QUERY_PLAN") }
            return
        }
        // These are read-only capabilities, not a general-purpose request signer.
        // Changes in API versions, products, pairs and projections are data.
        let futures = matches(path, #"^/(fapi|dapi)/v[1-9][0-9]?/(positionRisk|openOrders|openAlgoOrders|allOrders|userTrades|balance|income|commissionRate)$"#)
        let spot = matches(path, #"^/api/v[1-9][0-9]?/(openOrders|allOrders|myTrades|account/commission)$"#)
        let assets = matches(path, #"^/sapi/v[1-9][0-9]?/asset/(wallet/balance|tradeFee)$"#)
        let earn = matches(path, #"^/sapi/v1/simple-earn/(flexible|locked)/position$"#) ||
                   path == "/sapi/v1/simple-earn/flexible/history/redemptionRecord"
        let config = path == "/fapi/v1/symbolConfig" || path == "/fapi/v1/accountConfig"
        if config {
            try check(weeklyLimit == nil && (path.hasSuffix("/symbolConfig") ? symbol != nil : symbol == nil),
                      "INVALID_QUERY_PLAN")
        }
        if let pairs = symbols {
            try check(["/api/v3/myTrades", "/api/v3/allOrders"].contains(path) &&
                      symbol == nil && weeklyLimit == nil && !pairs.isEmpty && (1...7).contains(days ?? 1) &&
                      pairs.count * (days ?? 1) <= 14 &&
                      Set(pairs).count == pairs.count &&
                      pairs.allSatisfy({ matches($0, #"^[A-Z0-9]{1,24}(USDC|USDT)$"#) }), "INVALID_QUERY_PLAN")
        }
        if days != nil { try check(symbols != nil, "INVALID_QUERY_PLAN") }
        if earn || isSpot { try check(symbol == nil && weeklyLimit == nil, "INVALID_QUERY_PLAN") }
        try check((futures || spot || assets || earn || isSpot || config) && matches(name, #"^[a-zA-Z0-9_.-]{1,48}$"#),
                  "INVALID_QUERY_PLAN")
        if let pair = symbol {
            try check(matches(pair, #"^[A-Z0-9_]{2,32}$"#), "INVALID_QUERY_PLAN")
        }
        if isFee { try check(symbol != nil, "INVALID_QUERY_PLAN") }
        if let limit = weeklyLimit {
            try check(symbol != nil && (1 ... 1000).contains(limit) &&
                      (path.hasSuffix("/userTrades") || path.hasSuffix("/allOrders") ||
                       path.hasSuffix("/myTrades")), "INVALID_QUERY_PLAN")
        }
        if isWallet {
            try check(wallet == "Trading Bots" && symbol == nil && weeklyLimit == nil, "INVALID_QUERY_PLAN")
        } else {
            try check(wallet == nil, "INVALID_QUERY_PLAN")
        }
    }
}

struct QueryPlan: Decodable {
    let version: Int
    let columns: [String: [String]]
    let queries: [Query]

    static func load(_ digest: String) throws -> QueryPlan {
        try check(matches(digest, "^[a-f0-9]{64}$"), "INVALID_QUERY_PLAN")
        guard let directory = Bundle.main.executableURL?.resolvingSymlinksInPath().deletingLastPathComponent()
        else { throw Failure("INVALID_QUERY_PLAN") }
        let path = directory.appendingPathComponent("queries-" + digest + ".json").path
        let fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard fd >= 0 else { throw Failure("INVALID_QUERY_PLAN") }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        var info = stat()
        try check(fstat(fd, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG &&
                  info.st_uid == getuid() && info.st_mode & 0o077 == 0 &&
                  info.st_size > 0 && info.st_size <= 65536, "INVALID_QUERY_PLAN")
        let bytes = file.readData(ofLength: 65537)
        try check(bytes.count == info.st_size && hex(SHA256.hash(data: bytes)) == digest, "INVALID_QUERY_PLAN")
        guard let object = try? JSONSerialization.jsonObject(with: bytes) as? Object,
              Set(object.keys) == ["version", "columns", "queries"],
              let items = object["queries"] as? [Object],
              items.allSatisfy({ Set($0.keys).isSubset(of: ["name", "path", "columns", "symbol", "weeklyLimit", "wallet", "symbols", "days"]) }),
              let plan = try? JSONDecoder().decode(QueryPlan.self, from: bytes),
              [1, 2].contains(plan.version), !plan.queries.isEmpty,
              plan.queries.filter({ !$0.isEquityInfo }).count <= (plan.version == 1 ? 32 : 37),
              plan.queries.filter({ $0.isEquityInfo }).count <= (plan.version == 1 ? 0 : 8),
              Set(plan.queries.map(\.name)).count == plan.queries.count,
              plan.queries.filter({ $0.isWallet }).count <= 1
        else { throw Failure("INVALID_QUERY_PLAN") }
        for query in plan.queries {
            try query.validate()
            guard let names = plan.columns[query.columns], !names.isEmpty, names.count <= 32,
                  Set(names).count == names.count,
                  !query.isEquityInfo || Set(names) == ["symbol", "tradability", "fractionable", "stepSize",
                                                        "minQty", "maxQty", "minNotional", "maxNotional"],
                  query.path != "/fapi/v1/accountConfig" || Set(names).isSubset(of: ["dualSidePosition", "multiAssetsMargin"]),
                  names.allSatisfy({ matches($0, "^[A-Za-z][a-zA-Z0-9]{0,47}$") })
            else { throw Failure("INVALID_QUERY_PLAN") }
        }
        return plan
    }
}

// Do not apply URL rewriting or automatic retries to authenticated requests.
final class Reader {
    private let credentials: Credentials
    private let session: URLSession
    private var unavailable: [String: String] = [:]
    private var remaining = 1024 * 1024
    private var noFreeBNB: Bool?
    private var spotObservation: Object?
    private var stopOptionalAt: Int64 = .max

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
        return try issue(endpoint + "?" + query + "&signature=" + mac)
    }

    private func issue(_ address: String) throws -> Any {
        guard let url = URL(string: address),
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
        try check(!(300..<400).contains(status), "READ_FAILED")
        try check(data.count <= 4 * 1024 * 1024, "SIZE_LIMIT")
        guard let value = try? JSONSerialization.jsonObject(with: data) else { throw Failure("INVALID_RESPONSE") }
        if let code = (value as? Object)?["code"] as? Int, (-999999 ... -1).contains(code) {
            throw Failure("BINANCE_\(code)")
        }
        try check(status == 200, "HTTP_\(status)")
        return value
    }

    private func account(captureSpot: Bool = false) throws -> String {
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
        let requested = now()
        guard let raw = try get("https://api.binance.com/api/v3/account", "omitZeroBalances=true&") as? Object,
              let uid = raw["uid"], CFGetTypeID(uid as CFTypeRef) != CFBooleanGetTypeID(),
              matches(String(describing: uid), "^[1-9][0-9]{0,23}$")
        else { throw Failure("IDENTITY_UNAVAILABLE") }
        // The identity, account permissions and raw account response stay in this process.
        if captureSpot {
            var view: Object = ["request_ms": requested, "as_of_ms": now()]
            if let rows = raw["balances"] as? [Object] {
                let selected = rows.map { row in row.filter { ["asset", "free", "locked"].contains($0.key) } }
                let size = try JSONSerialization.data(withJSONObject: selected).count
                if size <= remaining {
                    remaining -= size
                    view["rows"] = selected
                } else { view["gap"] = "SIZE_LIMIT" }
            } else { view["gap"] = "INVALID_RESPONSE" }
            spotObservation = view
        }
        noFreeBNB = nil
        if let rows = raw["balances"] as? [Object], !rows.isEmpty,
           rows.allSatisfy({ $0["asset"] is String }) {
            let matchesBNB = rows.filter { $0["asset"] as? String == "BNB" }
            if matchesBNB.isEmpty { noFreeBNB = true } // omitZeroBalances
            else if matchesBNB.count == 1, let free = matchesBNB.first?["free"] as? String {
                noFreeBNB = matches(free, #"^0+(\.0+)?$"#)
            }
        }
        return hex(SHA256.hash(data: Data("binance-main:\(uid)".utf8)))
    }

    // Only complete, stable pages are offered as a current product list.
    private func earnRows(_ query: Query, until end: Int64) throws -> [Object] {
        var rows: [Object] = []
        var expected: Int?
        let range = query.path.hasSuffix("/redemptionRecord") ? "startTime=\(end - 86400000)&endTime=\(end - 1)&" : ""
        for page in 1...10 {
            try check(now() < stopOptionalAt, "READ_FAILED")
            guard let result = try get("https://" + query.host + query.path,
                                       range + "current=\(page)&size=100&") as? Object,
                  let total = result["total"] as? Int, total >= 0, total <= 1000,
                  expected == nil || expected == total, let batch = result["rows"] as? [Object],
                  batch.count <= 100, rows.count + batch.count <= total else { throw Failure("INVALID_RESPONSE") }
            expected = total
            rows += batch
            if rows.count == total { return rows }
            try check(!batch.isEmpty, "INVALID_RESPONSE")
        }
        throw Failure("SIZE_LIMIT")
    }

    private func read(_ query: Query, keys: Set<String>, window: (Int64,Int64)? = nil,
                      pair: String? = nil, details: Bool = false) -> Object {
        let start = now()
        let instrument = pair ?? query.symbol
        var params = instrument.map { "symbol=\($0)&" } ?? ""
        var meta: Object = ["request_ms": start]
        if let (from, to) = window, let limit = pair == nil ? query.weeklyLimit : 1000 {
            params += "startTime=\(from)&endTime=\(to-1)&limit=\(limit)&"
            meta["start_ms"] = from
            meta["end_ms"] = to
            meta["symbol"] = instrument
        }
        if query.isWallet { params = "quoteAsset=BTC&needBalanceDetail=true&" }
        do {
            try check(now() < stopOptionalAt, "READ_FAILED")
            let raw: Any
            if query.isEquityInfo, let ticker = query.symbol {
                // This single MARKET_DATA endpoint takes an API-key header, no signature.
                let value = try issue("https://api.binance.com/sapi/v1/equity/market/exchangeInfo?symbol=" + ticker)
                guard let response = value as? Object, response["timezone"] as? String == "UTC",
                      let rows = response["symbols"] as? [Object], rows.count <= 1 else {
                    throw Failure("INVALID_RESPONSE")
                }
                raw = rows
            } else {
                raw = try query.isEarn ? earnRows(query, until: start) : get("https://" + query.host + query.path, params)
            }
            let received = now()
            var view: Object = [:]
            if let walletName = query.wallet {
                guard let wallets = raw as? [Object] else { throw Failure("INVALID_RESPONSE") }
                let matches = wallets.filter { $0["walletName"] as? String == walletName }
                if details {
                    view["wallets"] = wallets.filter { $0["walletName"] as? String != walletName }.map { item -> Object in
                        var part = item.filter { ["walletName", "activate", "balance"].contains($0.key) }
                        if let balances = item["assetBalances"] as? [Object] {
                            part["assetBalances"] = balances.map { row in row.filter { keys.contains($0.key) } }
                        }
                        return part
                    }
                }
                if matches.count == 1, let wallet = matches.first, let balances = wallet["assetBalances"] as? [Object] {
                    var selected = wallet.filter { ["walletName","activate","balance"].contains($0.key) }
                    selected["assetBalances"] = balances.map { row in row.filter { keys.contains($0.key) } }
                    view["wallet"] = selected
                } else {
                    view["gap"] = matches.count == 1 ? "BOT_DETAIL_MISSING" : "BOT_WALLET_MISSING"
                }
            } else {
                let rows: [Object]
                if let list = raw as? [Object] {
                    rows = list
                } else if let single = raw as? Object,
                          query.path.hasSuffix("/commission") || query.path.hasSuffix("/commissionRate") ||
                          query.path == "/fapi/v1/accountConfig" {
                    rows = [single]
                } else { throw Failure("INVALID_RESPONSE") }
                var selected: [Object] = []
                for row in rows {
                    if let symbol = instrument, row["symbol"] as? String != symbol {
                        throw Failure("INVALID_RESPONSE")
                    }
                    if query.path.hasSuffix("/positionRisk") {
                        guard let amount = row["positionAmt"] as? String,
                              matches(amount, #"^-?[0-9]+(\.[0-9]+)?$"#) else { throw Failure("INVALID_RESPONSE") }
                        if matches(amount, #"^-?0+(\.0+)?$"#) { continue }
                    }
                    selected.append(row.filter { keys.contains($0.key) })
                }
                view["rows"] = selected
                if let limit = pair == nil ? query.weeklyLimit : 1000, rows.count >= limit { view["truncated"] = true }
            }
            var size = try JSONSerialization.data(withJSONObject: view).count
            if size > remaining, view.removeValue(forKey: "wallets") != nil {
                // Keep a verified bot slice even when other wallets exceed the receipt budget.
                size = try JSONSerialization.data(withJSONObject: view).count
            }
            try check(size <= remaining, "SIZE_LIMIT")
            remaining -= size
            meta["as_of_ms"] = received
            return meta.merging(view) { first, _ in first }
        } catch {
            meta["as_of_ms"] = now()
            meta["gap"] = (error as? Failure)?.code ?? "INVALID_RESPONSE"
            return meta
        }
    }

    func collect(_ plan: QueryPlan, digest: String) throws -> Object {
        defer { session.invalidateAndCancel() }
        let identity = try account()
        try send(["verify": identity])
        try check(readLine() == "MATCH", "ACCOUNT_MISMATCH")
        let start = now()
        var results: Object = [:]
        var end: Int64?
        stopOptionalAt = start + 90000
        let mandatory = plan.queries.filter {
            !$0.isWallet && !$0.isFee && !$0.isSpot && !$0.isEarn && !$0.isEquityInfo && $0.symbols == nil
        }
        for query in mandatory.filter({ $0.weeklyLimit == nil }) + mandatory.filter({ $0.weeklyLimit != nil }) {
            let columns = Set(plan.columns[query.columns]!)
            if query.weeklyLimit == nil {
                results[query.name] = read(query, keys: columns)
            } else {
                let week: Int64 = 7 * 86400000
                let last = end ?? now()
                end = last
                results[query.name] = [last, last - week].map {
                    read(query, keys: columns, window: ($0 - week, $0))
                }
            }
        }
        let endIdentity = try account(captureSpot: plan.queries.contains(where: { $0.isSpot }))
        for query in plan.queries where query.isSpot { results[query.name] = spotObservation }
        try check(identity == endIdentity, "IDENTITY_CHANGED")
        // A failed wallet check cannot invalidate separately verified derivatives.
        for query in plan.queries where query.isWallet {
            var result = read(query, keys: Set(plan.columns[query.columns]!), details: plan.version == 2)
            if result["wallet"] != nil || result["wallets"] != nil {
                do {
                    let after = try account()
                    try check(identity == after, "IDENTITY_CHANGED")
                } catch {
                    result = ["request_ms": result["request_ms"]!, "as_of_ms": now(),
                              "gap": (error as? Failure)?.code ?? "IDENTITY_UNAVAILABLE"]
                }
            }
            results[query.name] = result
        }
        for query in plan.queries where query.isEarn {
            results[query.name] = read(query, keys: Set(plan.columns[query.columns]!))
        }
        // Rate checks are optional. Never lose an already verified
        // position or bot balance to a rate limit, stale fee or missing discount.
        let fees = plan.queries.filter(\.isFee)
        if !fees.isEmpty {
            let before = noFreeBNB
            var checked: [String: Object] = [:]
            for query in fees {
                if now() - start > 90000 {
                    let t = now()
                    checked[query.name] = ["request_ms": t, "as_of_ms": t, "gap": "READ_FAILED"]
                } else {
                    checked[query.name] = read(query, keys: Set(plan.columns[query.columns]!))
                }
            }
            if checked.values.contains(where: { $0["rows"] != nil }) {
                do {
                    let after = try account()
                    try check(identity == after, "IDENTITY_CHANGED")
                    for key in Array(checked.keys) where checked[key]?["rows"] != nil {
                        checked[key]?["no_free_bnb"] = before == true && noFreeBNB == true
                    }
                } catch {
                    for key in Array(checked.keys) where checked[key]?["rows"] != nil {
                        checked[key] = ["request_ms": checked[key]!["request_ms"]!, "as_of_ms": now(),
                                        "gap": (error as? Failure)?.code ?? "IDENTITY_UNAVAILABLE"]
                    }
                }
            }
            for (key, item) in checked { results[key] = item }
        }
        let through = now()
        let optional = plan.queries.filter { $0.symbols != nil || $0.isEarn }
        for query in optional where query.symbols != nil {
            var segments: [Object] = []
            for offset in 0..<(query.days ?? 1) {
                let limit = through - Int64(offset) * 86400000
                for pair in query.symbols! {
                    segments.append(read(query, keys: Set(plan.columns[query.columns]!),
                                         window: (limit - 86400000, limit), pair: pair))
                }
            }
            results[query.name] = segments
        }
        if !optional.isEmpty {
            do {
                let verified = try account()
                try check(identity == verified, "IDENTITY_CHANGED")
            } catch {
                for query in optional {
                    let gap = (error as? Failure)?.code ?? "IDENTITY_UNAVAILABLE"
                    if let segments = results[query.name] as? [Object] {
                        results[query.name] = segments.map { item -> Object in
                            var failed = item.filter { ["symbol", "start_ms", "end_ms", "request_ms"].contains($0.key) }
                            failed["gap"] = gap
                            failed["as_of_ms"] = now()
                            return failed
                        }
                    } else {
                        results[query.name] = ["request_ms": start, "as_of_ms": now(), "gap": gap]
                    }
                }
            }
        }
        // Public parameters are optional. Complete the account and its identity checks first.
        for query in plan.queries where query.isEquityInfo {
            results[query.name] = read(query, keys: Set(plan.columns[query.columns]!))
        }
        return ["schema": "binance-keychain-reads-v1", "account": identity,
                "started_ms": start, "completed_ms": now(), "queries": results, "profile_sha256": digest]
    }
}

func send(_ result: Object) throws {
    var data = try JSONSerialization.data(withJSONObject: result)
    data.append(10)
    try FileHandle.standardOutput.write(contentsOf: data)
}

func main() throws {
    let args = CommandLine.arguments
    try check(args.count >= 2 && isatty(STDOUT_FILENO) == 0, "HOST_REQUIRED")
    let mode = args[1]
    if ["--status", "--authorize-reader"].contains(mode) {
        try check(args.count == 2, "HOST_REQUIRED")
        _ = try Vault.load(interactive: mode == "--authorize-reader")
        try send(["status": "AVAILABLE"])
        return
    }
    try check(args.count == 3 && ["--collect", "--setup", "--check-profile"].contains(mode), "HOST_REQUIRED")
    let plan = try QueryPlan.load(args[2])
    if mode == "--check-profile" {
        try send(["status": "VALID", "profile_sha256": args[2], "queries": plan.queries.count])
        return
    }
    let credentials = try mode == "--setup" ? secureEntry() : Vault.load()
    let receipt = try Reader(credentials).collect(plan, digest: args[2])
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
