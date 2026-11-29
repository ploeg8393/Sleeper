import Foundation
import Capacitor
import WebKit

@objc(EspnAuthPlugin)
public class EspnAuthPlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "EspnAuthPlugin"
    public let jsName = "EspnAuth"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "getStoredCookies", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "loginAndGetCookies", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "fetchWithCookies", returnType: CAPPluginReturnPromise)
    ]

    @objc func getStoredCookies(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            WKWebsiteDataStore.default().httpCookieStore.getAllCookies { cookies in
                var espnS2 = ""
                var swid = ""
                for cookie in cookies where cookie.domain.contains("espn.com") {
                    if cookie.name == "espn_s2" { espnS2 = cookie.value }
                    if cookie.name == "SWID" { swid = cookie.value }
                }
                call.resolve(["espnS2": espnS2, "swid": swid])
            }
        }
    }

    @objc func loginAndGetCookies(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            let vc = EspnLoginWebViewController()
            vc.onCookiesCaptured = { espnS2, swid in
                call.resolve(["espnS2": espnS2, "swid": swid])
            }
            vc.onCancelled = {
                call.reject("ESPN sign-in closed by user.")
            }
            let nav = UINavigationController(rootViewController: vc)
            self.bridge?.viewController?.present(nav, animated: true)
        }
    }

    @objc func fetchWithCookies(_ call: CAPPluginCall) {
        guard let urlStr = call.getString("url"), let url = URL(string: urlStr) else {
            call.reject("Missing URL")
            return
        }
        let espnS2 = call.getString("espnS2") ?? ""
        let swid = call.getString("swid") ?? ""
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if !espnS2.isEmpty && !swid.isEmpty {
            request.setValue("espn_s2=\(espnS2); SWID=\(swid)", forHTTPHeaderField: "Cookie")
        }
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let error = error {
                call.reject(error.localizedDescription)
                return
            }
            let status = (response as? HTTPURLResponse)?.statusCode ?? 200
            let body = data.flatMap { String(data: $0, encoding: .utf8) } ?? ""
            call.resolve(["status": status, "data": body])
        }.resume()
    }
}

class EspnLoginWebViewController: UIViewController, WKNavigationDelegate {
    var webView: WKWebView!
    var onCookiesCaptured: ((String, String) -> Void)?
    var onCancelled: (() -> Void)?
    private var resolved = false

    override func viewDidLoad() {
        super.viewDidLoad()
        title = "Sign In to ESPN"
        navigationItem.leftBarButtonItem = UIBarButtonItem(barButtonSystemItem: .cancel, target: self, action: #selector(cancelTapped))
        webView = WKWebView(frame: view.bounds)
        webView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        webView.navigationDelegate = self
        view.addSubview(webView)
        if let url = URL(string: "https://www.espn.com/fantasy/") {
            webView.load(URLRequest(url: url))
        }
    }

    @objc func cancelTapped() {
        dismiss(animated: true) {
            if !self.resolved { self.onCancelled?() }
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        WKWebsiteDataStore.default().httpCookieStore.getAllCookies { cookies in
            var espnS2 = ""
            var swid = ""
            for cookie in cookies where cookie.domain.contains("espn.com") {
                if cookie.name == "espn_s2" { espnS2 = cookie.value }
                if cookie.name == "SWID" { swid = cookie.value }
            }
            if !espnS2.isEmpty && !swid.isEmpty && !self.resolved {
                self.resolved = true
                self.dismiss(animated: true) {
                    self.onCookiesCaptured?(espnS2, swid)
                }
            }
        }
    }
}
