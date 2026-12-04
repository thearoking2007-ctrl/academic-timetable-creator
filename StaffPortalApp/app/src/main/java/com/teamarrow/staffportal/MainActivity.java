package com.teamarrow.staffportal;

import android.annotation.SuppressLint;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Bundle;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Context;
import androidx.core.app.NotificationCompat;
import android.webkit.JavascriptInterface;
import android.app.PendingIntent;
import android.content.Intent;
import android.util.Log;

import com.google.firebase.FirebaseApp;
import com.google.firebase.FirebaseOptions;
import com.google.firebase.messaging.FirebaseMessaging;

public class MainActivity extends AppCompatActivity {

    private WebView webView;
    private static final int PERMISSION_REQUEST_CODE = 101;
    private String fcmToken = "";

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        // Manually initialize Firebase (no google-services plugin)
        if (FirebaseApp.getApps(this).isEmpty()) {
            FirebaseOptions options = new FirebaseOptions.Builder()
                .setApplicationId("1:449221696057:android:8fc77cdb3b0e07859e4be8")
                .setApiKey("AIzaSyB_VHX9maAbWm3SLfNnH-8Ljj0yxXTb1sw")
                .setProjectId("team-arrow-staff-portal")
                .setGcmSenderId("449221696057")
                .setStorageBucket("team-arrow-staff-portal.firebasestorage.app")
                .setDatabaseUrl("https://team-arrow-staff-portal-default-rtdb.firebaseio.com")
                .build();
            FirebaseApp.initializeApp(this, options);
        }

        // Fetch the FCM Registration Token
        FirebaseMessaging.getInstance().getToken()
            .addOnCompleteListener(task -> {
                if (!task.isSuccessful()) {
                    Log.w("StaffPortalApp", "Fetching FCM registration token failed", task.getException());
                    return;
                }
                fcmToken = task.getResult();
                Log.d("StaffPortalApp", "FCM Token: " + fcmToken);
            });

        // Request Notification Permission for Android 13+
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                ActivityCompat.requestPermissions(this, new String[]{android.Manifest.permission.POST_NOTIFICATIONS}, PERMISSION_REQUEST_CODE);
            }
        }

        // Initialize Notification Channel immediately so background pushes work
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationManager notificationManager = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            NotificationChannel channel = new NotificationChannel(
                    "StaffPortalTimetableUpdates",
                    "Timetable Updates",
                    NotificationManager.IMPORTANCE_HIGH
            );
            channel.setDescription("Notifications for cover assignments and timetable changes");
            if (notificationManager != null) {
                notificationManager.createNotificationChannel(channel);
            }
        }

        webView = findViewById(R.id.webview);
        
        // Configure WebSettings to support our Firebase PWA
        WebSettings webSettings = webView.getSettings();
        webSettings.setJavaScriptEnabled(true);
        webSettings.setDomStorageEnabled(true); // Required for localStorage
        webSettings.setDatabaseEnabled(true);
        webSettings.setAllowFileAccess(true);
        webSettings.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.setWebViewClient(new WebViewClient());
        webView.setWebChromeClient(new WebChromeClient());

        // Bind the native Android interface to a javascript object named "Android"
        webView.addJavascriptInterface(new WebAppInterface(this), "Android");

        // Load the local PWA index.html from assets
        webView.loadUrl("file:///android_asset/index.html");

        // If the activity was started from a notification click
        handleIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent); // replace old intent
        handleIntent(intent);
    }

    private void handleIntent(Intent intent) {
        if (intent != null && intent.hasExtra("highlight_period")) {
            String period = intent.getStringExtra("highlight_period");
            Log.d("StaffPortalApp", "Highlighting period: " + period);
            // Must evaluate JS on UI Thread
            webView.post(() -> {
                webView.evaluateJavascript("if (window.highlightPeriod) { window.highlightPeriod('" + period + "'); }", null);
            });
        }
    }

    public class WebAppInterface {
        Context mContext;
        WebAppInterface(Context c) {
            mContext = c;
        }

        @JavascriptInterface
        public void showNotification(String title, String message, String periodLabel) {
            NotificationManager notificationManager = (NotificationManager) mContext.getSystemService(Context.NOTIFICATION_SERVICE);
            
            String channelId = "staff_portal_alerts";
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                NotificationChannel channel = new NotificationChannel(
                    channelId,
                    "Class Alerts",
                    NotificationManager.IMPORTANCE_HIGH
                );
                notificationManager.createNotificationChannel(channel);
            }

            Intent intent = new Intent(mContext, MainActivity.class);
            intent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
            if (periodLabel != null && !periodLabel.isEmpty()) {
                intent.putExtra("highlight_period", periodLabel);
            }
            
            int pendingFlags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                pendingFlags |= PendingIntent.FLAG_IMMUTABLE;
            }
            PendingIntent pendingIntent = PendingIntent.getActivity(mContext, 0, intent, pendingFlags);

            NotificationCompat.Builder builder = new NotificationCompat.Builder(mContext, channelId)
                    .setSmallIcon(R.mipmap.ic_launcher)
                    .setContentTitle(title)
                    .setContentText(message)
                    .setContentIntent(pendingIntent)
                    .setPriority(NotificationCompat.PRIORITY_HIGH)
                    .setAutoCancel(true);

            notificationManager.notify((int) System.currentTimeMillis(), builder.build());
        }

        @JavascriptInterface
        public String getFcmToken() {
            return fcmToken;
        }
    }

    // Handle back button for internal WebView navigation instead of closing the app immediately
    @Override
    public void onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }
}
