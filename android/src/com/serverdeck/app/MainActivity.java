package com.serverdeck.app;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Bundle;
import android.os.Environment;
import android.text.Html;
import android.text.InputType;
import android.webkit.CookieManager;
import android.webkit.SslErrorHandler;
import android.webkit.URLUtil;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.Toast;

/**
 * ServerDeck for Android: the ServerDeck page (direct connect or Tailscale address) in a WebView.
 * Stays on that one server - other links open in the browser - and never accepts a bad certificate.
 * Push alerts come through the ntfy app, not this one.
 */
public class MainActivity extends Activity {
    static final String DEFAULT_URL = "__DEFAULT_URL__";      // filled in by build.ps1 (may be empty)
    static final String OFFLINE = "serverdeck-app://";

    WebView web;
    SharedPreferences prefs;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        prefs = getSharedPreferences("deck", MODE_PRIVATE);
        getWindow().setStatusBarColor(0xff1a1f27);
        getWindow().setNavigationBarColor(0xff12151b);
        web = new WebView(this);
        web.setBackgroundColor(0xff12151b);
        setContentView(web);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setSupportMultipleWindows(false);
        s.setUserAgentString(s.getUserAgentString() + " ServerDeckApp/1");
        CookieManager.getInstance().setAcceptCookie(true);

        web.setWebChromeClient(new WebChromeClient());
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                Uri u = r.getUrl();
                if (OFFLINE.startsWith(u.getScheme() + "://")) {
                    if ("settings".equals(u.getHost())) askUrl(false); else load();
                    return true;
                }
                if (sameServer(u)) return false;
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, u));
                } catch (ActivityNotFoundException e) {
                    Toast.makeText(MainActivity.this, "No app can open " + u, Toast.LENGTH_LONG).show();
                }
                return true;
            }

            @Override
            public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) offline(String.valueOf(e.getDescription()));
            }

            @Override
            public void onReceivedSslError(WebView v, SslErrorHandler h, SslError e) {
                h.cancel();                      // never click through a certificate warning
                offline("the server's certificate isn't valid (" + e.getPrimaryError() + ")");
            }
        });
        web.setDownloadListener((url, agent, disposition, mime, length) -> download(url, disposition, mime));

        if (saved != null) {
            web.restoreState(saved);
        } else if (base().isEmpty()) {
            askUrl(true);
        } else {
            load();
        }
    }

    static String baseUrl(SharedPreferences p) {
        return p.getString("url", DEFAULT_URL.startsWith("__") ? "" : DEFAULT_URL);
    }

    String base() {
        return baseUrl(prefs);
    }

    boolean sameServer(Uri u) {
        Uri b = Uri.parse(base());
        return "https".equals(u.getScheme()) && u.getHost() != null && u.getHost().equalsIgnoreCase(b.getHost())
                && u.getPort() == b.getPort();
    }

    void load() {
        if (base().isEmpty()) askUrl(true); else web.loadUrl(base());
    }

    void askUrl(boolean first) {
        EditText in = new EditText(this);
        in.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        in.setHint("https://deck.example.com:7443");
        in.setText(base());
        in.setSingleLine();
        AlertDialog.Builder d = new AlertDialog.Builder(this)
                .setTitle("ServerDeck address")
                .setMessage("The address of your ServerDeck: direct connect (https://name:port) or your Tailscale name.")
                .setView(in)
                .setCancelable(!first)
                .setPositiveButton("Connect", (dlg, w) -> {
                    String url = in.getText().toString().trim();
                    if (!url.contains("://")) url = "https://" + url;
                    if (!url.startsWith("https://")) {
                        Toast.makeText(this, "Only https:// addresses", Toast.LENGTH_LONG).show();
                        askUrl(first);
                        return;
                    }
                    if (!url.endsWith("/")) url += "/";
                    prefs.edit().putString("url", url).apply();
                    web.clearHistory();
                    web.loadUrl(url);
                });
        if (!first) d.setNegativeButton("Cancel", null);
        d.show();
    }

    void offline(String why) {
        String html = "<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
                + "<body style='margin:0;min-height:100vh;display:grid;place-items:center;background:#12151b;color:#e6e9ef;"
                + "font:15px/1.5 sans-serif;text-align:center;padding:16px;box-sizing:border-box'><div>"
                + "<h2 style='margin:0 0 8px'>Can't reach ServerDeck</h2>"
                + "<p style='color:#98a1b3;margin:0 0 4px'>" + Html.escapeHtml(why) + "</p>"
                + "<p style='color:#98a1b3;margin:0 0 18px'>" + Html.escapeHtml(base()) + "</p>"
                + "<a href='" + OFFLINE + "retry' style='display:inline-block;padding:10px 20px;border-radius:8px;"
                + "background:#6d96ff;color:#fff;text-decoration:none;font-weight:600'>Try again</a><br><br>"
                + "<a href='" + OFFLINE + "settings' style='color:#6d96ff'>Change address</a></div>";
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
    }

    void download(String url, String disposition, String mime) {
        Uri u = Uri.parse(url);
        if (!sameServer(u)) return;
        DownloadManager.Request r = new DownloadManager.Request(u);
        String cookie = CookieManager.getInstance().getCookie(url);
        if (cookie != null) r.addRequestHeader("Cookie", cookie);
        String name = URLUtil.guessFileName(url, disposition, mime);
        r.setTitle(name);
        r.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
        r.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
        ((DownloadManager) getSystemService(DOWNLOAD_SERVICE)).enqueue(r);
        Toast.makeText(this, "Downloading " + name, Toast.LENGTH_SHORT).show();
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) {
            web.goBack();
            return;
        }
        new AlertDialog.Builder(this)
                .setTitle("ServerDeck")
                .setItems(new String[]{"Reload", "Change address", "Close the app"}, (dlg, which) -> {
                    if (which == 0) load();
                    else if (which == 1) askUrl(false);
                    else finish();
                })
                .show();
    }

    @Override
    protected void onPause() {
        super.onPause();
        CookieManager.getInstance().flush();     // stay logged in after Android closes the app
        // the widget uses the same login: keep a copy of the session cookie for it, then let it refresh
        String cookie = base().isEmpty() ? null : CookieManager.getInstance().getCookie(base());
        prefs.edit().putString("cookie", cookie == null ? "" : cookie).apply();
        DeckWidget.poke(this);
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }
}
