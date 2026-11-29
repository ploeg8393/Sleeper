package com.fantasyinsights.app;

import android.app.Dialog;
import android.os.Handler;
import android.os.Looper;
import android.view.ViewGroup;
import android.webkit.CookieManager;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.LinearLayout;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;

@CapacitorPlugin(name = "EspnAuth")
public class EspnAuthPlugin extends Plugin {

    private String extractCookieValue(String rawCookies, String key) {
        if (rawCookies == null) return null;
        String[] parts = rawCookies.split(";");
        for (String part : parts) {
            String trimmed = part.trim();
            if (trimmed.startsWith(key + "=")) {
                return trimmed.substring((key + "=").length());
            }
        }
        return null;
    }

    @PluginMethod
    public void getStoredCookies(PluginCall call) {
        String cookies = CookieManager.getInstance().getCookie("https://fantasy.espn.com");
        String espnS2 = extractCookieValue(cookies, "espn_s2");
        String swid = extractCookieValue(cookies, "SWID");
        JSObject ret = new JSObject();
        ret.put("espnS2", espnS2 != null ? espnS2 : "");
        ret.put("swid", swid != null ? swid : "");
        call.resolve(ret);
    }

    @PluginMethod
    public void loginAndGetCookies(PluginCall call) {
        new Handler(Looper.getMainLooper()).post(() -> {
            Dialog dialog = new Dialog(getContext(), android.R.style.Theme_Black_NoTitleBar_Fullscreen);
            LinearLayout root = new LinearLayout(getContext());
            root.setOrientation(LinearLayout.VERTICAL);

            Button closeBtn = new Button(getContext());
            closeBtn.setText("Close ESPN Sign-In");
            closeBtn.setOnClickListener(v -> {
                dialog.dismiss();
                call.reject("ESPN sign-in closed by user.");
            });
            root.addView(closeBtn, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ));

            WebView webView = new WebView(getContext());
            WebSettings settings = webView.getSettings();
            settings.setJavaScriptEnabled(true);
            settings.setDomStorageEnabled(true);
            CookieManager.getInstance().setAcceptCookie(true);
            CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true);

            webView.setWebViewClient(new WebViewClient() {
                @Override
                public void onPageFinished(WebView view, String url) {
                    CookieManager.getInstance().flush();
                    String cookies = CookieManager.getInstance().getCookie("https://fantasy.espn.com");
                    String espnS2 = extractCookieValue(cookies, "espn_s2");
                    String swid = extractCookieValue(cookies, "SWID");
                    if (espnS2 != null && !espnS2.isEmpty() && swid != null && !swid.isEmpty()) {
                        JSObject ret = new JSObject();
                        ret.put("espnS2", espnS2);
                        ret.put("swid", swid);
                        dialog.dismiss();
                        call.resolve(ret);
                    }
                }
            });

            root.addView(webView, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1.0f
            ));
            dialog.setContentView(root);
            dialog.show();
            webView.loadUrl("https://www.espn.com/fantasy/");
        });
    }

    @PluginMethod
    public void fetchWithCookies(PluginCall call) {
        String urlStr = call.getString("url");
        String espnS2 = call.getString("espnS2", "");
        String swid = call.getString("swid", "");
        if (urlStr == null || urlStr.isEmpty()) {
            call.reject("Missing URL");
            return;
        }
        new Thread(() -> {
            try {
                URL url = new URL(urlStr);
                HttpURLConnection conn = (HttpURLConnection) url.openConnection();
                conn.setRequestMethod("GET");
                conn.setRequestProperty("Accept", "application/json");
                if (!espnS2.isEmpty() && !swid.isEmpty()) {
                    conn.setRequestProperty("Cookie", "espn_s2=" + espnS2 + "; SWID=" + swid);
                }
                int code = conn.getResponseCode();
                InputStream stream = (code >= 200 && code < 300) ? conn.getInputStream() : conn.getErrorStream();
                BufferedReader reader = new BufferedReader(new InputStreamReader(stream));
                StringBuilder sb = new StringBuilder();
                String line;
                while ((line = reader.readLine()) != null) {
                    sb.append(line);
                }
                reader.close();
                JSObject ret = new JSObject();
                ret.put("status", code);
                ret.put("data", sb.toString());
                call.resolve(ret);
            } catch (Exception e) {
                call.reject(e.getMessage());
            }
        }).start();
    }
}
