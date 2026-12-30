package com.prician.stocktracker;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import androidx.webkit.WebViewAssetLoader;

import java.io.OutputStream;
import java.nio.charset.StandardCharsets;

/**
 * 주식 신호 트래커 — 단일 WebView 앱.
 *
 * assets/index.html (요약·가상추적·종목 시세·매매 규칙 + 예수금 수정 버튼) 을
 * WebViewAssetLoader 로 https://appassets.androidplatform.net/assets/ 로 제공하고,
 * local-api.js 가 오프라인 localStorage API(예수금·가상매매)를 담당합니다.
 * 설정(⚙)에서 백엔드 서버 URL을 넣으면 실시간 시세(backend/app.py)를 그대로 사용합니다.
 * 설정(⚙)의 기록 백업/복원은 기기 저장 기록을 JSON 파일로 저장(ACTION_CREATE_DOCUMENT)하거나
 * 파일에서 읽어(ACTION_GET_CONTENT → onShowFileChooser) 되돌립니다.
 */
public class MainActivity extends Activity {

    private static final String APP_HOST = "appassets.androidplatform.net";
    private static final String APP_ORIGIN = "https://" + APP_HOST;
    private static final String START_URL = APP_ORIGIN + "/assets/index.html";
    private static final int REQ_FILE_CHOOSER = 1001;
    private static final int REQ_SAVE_BACKUP = 1002;

    private WebView webView;
    private WebViewAssetLoader assetLoader;
    private ValueCallback<Uri[]> filePathCallback;
    private String pendingBackupJson;
    private String pendingBackupName;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        assetLoader = new WebViewAssetLoader.Builder()
                .setDomain(APP_HOST)
                .addPathHandler("/assets/", new WebViewAssetLoader.AssetsPathHandler(this))
                .build();

        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#f4f6f9"));
        setContentView(webView);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setLoadsImagesAutomatically(true);
        settings.setUseWideViewPort(true);
        settings.setLoadWithOverviewMode(true);
        settings.setSupportZoom(false);
        settings.setBuiltInZoomControls(false);
        settings.setDisplayZoomControls(false);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);
        // 사용자가 설정한 백엔드가 http 인 경우(같은 네트워크 등)에도 연결할 수 있게 허용
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);

        webView.addJavascriptInterface(new StockNative(), "StockNative");

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                             FileChooserParams params) {
                if (filePathCallback != null) {
                    filePathCallback.onReceiveValue(null);
                }
                filePathCallback = callback;
                try {
                    Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
                    intent.addCategory(Intent.CATEGORY_OPENABLE);
                    intent.setType("*/*");
                    startActivityForResult(Intent.createChooser(intent, "백업 파일 선택"), REQ_FILE_CHOOSER);
                    return true;
                } catch (Exception e) {
                    filePathCallback = null;
                    return false;
                }
            }
        });

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                return assetLoader.shouldInterceptRequest(request.getUrl());
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (uri == null) return false;
                if (APP_HOST.equals(uri.getHost())) return false;
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, uri));
                } catch (Exception ignored) {
                    // 열 수 있는 앱이 없으면 무시
                }
                return true;
            }
        });

        if (savedInstanceState != null) {
            if (webView.restoreState(savedInstanceState) == null) {
                webView.loadUrl(START_URL);
            }
        } else {
            webView.loadUrl(START_URL);
        }
    }

    /** 페이지의 기록 백업 버튼이 부르는 네이티브 저장 다리 (시스템 '파일 저장' 화면). */
    private class StockNative {
        @JavascriptInterface
        public void saveJson(final String filename, final String json) {
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    launchSaveBackup(filename, json);
                }
            });
        }
    }

    private void launchSaveBackup(String filename, String json) {
        try {
            Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
            intent.addCategory(Intent.CATEGORY_OPENABLE);
            intent.setType("application/json");
            intent.putExtra(Intent.EXTRA_TITLE, filename);
            pendingBackupJson = json;
            pendingBackupName = filename;
            startActivityForResult(intent, REQ_SAVE_BACKUP);
        } catch (Exception e) {
            pendingBackupJson = null;
            pendingBackupName = null;
            notifyBackupDone("백업 저장 화면을 열지 못했습니다.");
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_FILE_CHOOSER) {
            if (filePathCallback != null) {
                Uri[] result = (resultCode == RESULT_OK && data != null)
                        ? WebChromeClient.FileChooserParams.parseResult(resultCode, data)
                        : null;
                filePathCallback.onReceiveValue(result);
                filePathCallback = null;
            }
            return;
        }
        if (requestCode == REQ_SAVE_BACKUP) {
            String json = pendingBackupJson;
            String name = pendingBackupName;
            pendingBackupJson = null;
            pendingBackupName = null;
            if (resultCode != RESULT_OK || data == null || data.getData() == null || json == null) {
                notifyBackupDone("백업 저장을 취소했습니다.");
                return;
            }
            try (OutputStream os = getContentResolver().openOutputStream(data.getData())) {
                if (os == null) throw new IllegalStateException("출력 스트림을 열 수 없습니다.");
                os.write(json.getBytes(StandardCharsets.UTF_8));
                os.flush();
                notifyBackupDone("백업 파일을 저장했습니다: " + (name != null ? name : ""));
            } catch (Exception e) {
                notifyBackupDone("백업 파일을 저장하지 못했습니다.");
            }
        }
    }

    private void notifyBackupDone(final String message) {
        Toast.makeText(this, message, Toast.LENGTH_SHORT).show();
        if (webView != null) {
            webView.evaluateJavascript(
                    "window.__backupDone && window.__backupDone("
                            + org.json.JSONObject.quote(message) + ");", null);
        }
    }

    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        if (webView != null) {
            webView.saveState(outState);
        }
    }

    @SuppressWarnings("deprecation")
    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
