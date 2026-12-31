package com.bmsmonitor.companion;

import android.app.Activity;
import android.app.KeyguardManager;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.List;
import java.util.Locale;
import java.util.TimeZone;

/**
 * The only activity. Launched from the home screen it shows setup (ntfy server/topic, subscribe,
 * test notification). Launched from an alert's "Open in BookMyShow" button (bmsmon://open?...)
 * it waits for the phone to be unlocked, then hands the link to the BookMyShow app and closes.
 */
public class MainActivity extends Activity {
    private static final String TAG = "BmsCompanion";
    private static final String PREFS = "settings";
    private static final String NTFY_PACKAGE = "io.heckel.ntfy";
    private static final String SAMPLE_SHOWTIMES = "https://in.bookmyshow.com/explore/home";

    private SharedPreferences prefs;
    private final Handler ui = new Handler(Looper.getMainLooper());

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        // Entry point: either an alert link (hand off and close) or a normal launch (setup screen).
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        if (!handleAlertLink(getIntent())) showSetup();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        // singleTask: if the app is already open, a new alert link arrives here instead of onCreate.
        super.onNewIntent(intent);
        setIntent(intent);
        if (!handleAlertLink(intent)) showSetup();
    }

    // ------------------------------------------------------------------ alert links

    /**
     * If the activity was opened with bmsmon://open?..., make sure the phone is unlocked and then
     * route the link. Returns false for normal launches.
     */
    private boolean handleAlertLink(Intent intent) {
        Uri data = intent == null ? null : intent.getData();
        if (data == null || !"bmsmon".equals(data.getScheme()) || !"open".equals(data.getHost())) return false;
        final String link = data.toString();
        KeyguardManager km = (KeyguardManager) getSystemService(KEYGUARD_SERVICE);
        if (km != null && km.isKeyguardLocked() && Build.VERSION.SDK_INT >= 26) {
            // Normally Android already asked for the unlock before starting us; this covers the rest.
            Log.i(TAG, "keyguard locked: requesting unlock before opening BookMyShow");
            km.requestDismissKeyguard(this, new KeyguardManager.KeyguardDismissCallback() {
                @Override
                public void onDismissSucceeded() {
                    Log.i(TAG, "unlocked");
                    route(link);
                }

                @Override
                public void onDismissCancelled() {
                    Log.i(TAG, "unlock cancelled");
                    finish();
                }

                @Override
                public void onDismissError() {
                    Log.i(TAG, "unlock request failed; opening anyway (shown after unlock)");
                    route(link);
                }
            });
        } else {
            route(link);
        }
        return true;
    }

    /**
     * Ask LinkRouter for the ordered list of places to try (app seat layout, app showtimes,
     * browser...), then start the first one Android can open, and close this activity.
     */
    private void route(String link) {
        java.util.Map<String, String> q = LinkRouter.parseQuery(link);
        final PackageManager pm = getPackageManager();
        List<LinkRouter.Target> plan = LinkRouter.plan(q.get("seat"), q.get("show"), new LinkRouter.Resolver() {
            @Override
            public boolean appInstalled() {
                return pm.getLaunchIntentForPackage(LinkRouter.BMS_PACKAGE) != null;
            }

            @Override
            public boolean appHandles(String url) {
                Intent probe = new Intent(Intent.ACTION_VIEW, Uri.parse(url)).setPackage(LinkRouter.BMS_PACKAGE);
                List<ResolveInfo> r = pm.queryIntentActivities(probe, 0);
                return r != null && !r.isEmpty();
            }
        });
        for (LinkRouter.Target t : plan) {
            Intent intent;
            if (t.url == null) {
                intent = pm.getLaunchIntentForPackage(t.pkg);
                if (intent == null) continue;
            } else {
                intent = new Intent(Intent.ACTION_VIEW, Uri.parse(t.url));
                intent.addCategory(Intent.CATEGORY_BROWSABLE);
                if (t.pkg != null) intent.setPackage(t.pkg);
            }
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            try {
                startActivity(intent);
                Log.i(TAG, "opened: " + t);
                remember(t.reason + "\n" + (t.url == null ? t.pkg : t.url));
                Toast.makeText(this, t.reason, Toast.LENGTH_SHORT).show();
                finish();
                return;
            } catch (ActivityNotFoundException | SecurityException e) {
                Log.w(TAG, "could not open " + t + ": " + e);
            }
        }
        remember("Nothing could open: " + link);
        Toast.makeText(this, "No app could open this BookMyShow link", Toast.LENGTH_LONG).show();
        showSetup();
    }

    /** Save what was last opened (shown on the setup screen as "Last opened"). */
    private void remember(String what) {
        SimpleDateFormat f = new SimpleDateFormat("dd MMM HH:mm:ss", Locale.ENGLISH);
        f.setTimeZone(TimeZone.getTimeZone("Asia/Kolkata"));
        prefs.edit().putString("last_open", f.format(new Date()) + " IST — " + what).apply();
    }

    // ------------------------------------------------------------------ setup screen

    /** Show the setup screen and wire up its four buttons. */
    private void showSetup() {
        setContentView(R.layout.activity_main);
        final EditText server = findViewById(R.id.server);
        final EditText topic = findViewById(R.id.topic);
        server.setText(prefs.getString("server", "https://ntfy.sh"));
        topic.setText(prefs.getString("topic", ""));
        refreshStatus();

        ((Button) findViewById(R.id.save)).setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                save(server, topic);
                Toast.makeText(MainActivity.this, "Saved", Toast.LENGTH_SHORT).show();
            }
        });
        ((Button) findViewById(R.id.subscribe)).setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                if (!save(server, topic)) return;
                subscribeInNtfy();
            }
        });
        ((Button) findViewById(R.id.test)).setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                if (!save(server, topic)) return;
                sendTest((Button) v);
            }
        });
        ((Button) findViewById(R.id.handoff)).setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                route(testLink());
            }
        });
    }

    /** Status text: are ntfy and BookMyShow installed, and what was opened last. */
    private void refreshStatus() {
        PackageManager pm = getPackageManager();
        boolean bms = pm.getLaunchIntentForPackage(LinkRouter.BMS_PACKAGE) != null;
        boolean ntfy = pm.getLaunchIntentForPackage(NTFY_PACKAGE) != null;
        String text = (ntfy ? "✓ ntfy app installed" : "✗ ntfy app not found — install it from Play Store or F-Droid")
                + "\n" + (bms ? "✓ BookMyShow app installed" : "✗ BookMyShow app not found — links will open in the browser")
                + "\n\nLast opened: " + prefs.getString("last_open", "nothing yet");
        ((TextView) findViewById(R.id.status)).setText(text);
    }

    /** Validate and store the ntfy server and topic; returns false (with field errors) if invalid. */
    private boolean save(EditText server, EditText topic) {
        String s = server.getText().toString().trim().replaceAll("/+$", "");
        String t = topic.getText().toString().trim();
        if (!s.startsWith("https://") && !s.startsWith("http://")) {
            server.setError("Must start with https://");
            return false;
        }
        if (!t.matches("[A-Za-z0-9_-]{1,64}")) {
            topic.setError("Copy the topic from the dashboard (letters, digits, - and _)");
            return false;
        }
        prefs.edit().putString("server", s).putString("topic", t).apply();
        return true;
    }

    /** "Copy topic & open ntfy": put the topic on the clipboard and open the ntfy app. */
    private void subscribeInNtfy() {
        // ntfy:// deep links create a polling-only subscription in some ntfy builds, so copy the topic
        // and let the user add it with "+" (which keeps instant delivery).
        String topic = prefs.getString("topic", "");
        android.content.ClipboardManager cm = (android.content.ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
        if (cm != null) cm.setPrimaryClip(android.content.ClipData.newPlainText("ntfy topic", topic));
        Intent i = getPackageManager().getLaunchIntentForPackage(NTFY_PACKAGE);
        if (i != null) {
            i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(i);
            Toast.makeText(this, "Topic copied. In ntfy tap +, paste it, keep \"Instant delivery\" on, Subscribe.",
                    Toast.LENGTH_LONG).show();
            return;
        }
        Toast.makeText(this, "Install the ntfy app first", Toast.LENGTH_LONG).show();
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse("market://details?id=" + NTFY_PACKAGE)));
        } catch (ActivityNotFoundException e2) {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse("https://ntfy.sh/docs/subscribe/phone/")));
        }
    }

    /** A sample alert link (BookMyShow home page) for the test buttons. */
    private String testLink() {
        try {
            return "bmsmon://open?show=" + URLEncoder.encode(SAMPLE_SHOWTIMES, "UTF-8");
        } catch (java.io.UnsupportedEncodingException e) {
            throw new IllegalStateException(e);
        }
    }

    /**
     * "Send test notification": the phone itself posts an alert to ntfy (on a background thread,
     * since Android forbids network calls on the UI thread). It comes back through the ntfy app,
     * which proves the whole mobile-data path works.
     */
    private void sendTest(final Button button) {
        button.setEnabled(false);
        final String server = prefs.getString("server", "https://ntfy.sh");
        final String topic = prefs.getString("topic", "");
        new Thread(new Runnable() {
            @Override
            public void run() {
                String result;
                try {
                    JSONObject msg = new JSONObject();
                    msg.put("topic", topic);
                    msg.put("title", "Test alert from the companion app");
                    msg.put("message", "Lock the phone, then tap 'Open in BookMyShow' on this notification "
                            + "and unlock. BookMyShow should open.");
                    msg.put("priority", 5);
                    msg.put("tags", new JSONArray().put("movie_camera"));
                    msg.put("click", testLink());
                    JSONObject action = new JSONObject();
                    action.put("action", "view");
                    action.put("label", "Open in BookMyShow");
                    action.put("url", testLink());
                    msg.put("actions", new JSONArray().put(action));
                    HttpURLConnection c = (HttpURLConnection) new URL(server + "/").openConnection();
                    c.setConnectTimeout(15000);
                    c.setReadTimeout(15000);
                    c.setRequestMethod("POST");
                    c.setDoOutput(true);
                    c.setRequestProperty("Content-Type", "application/json");
                    try (OutputStream out = c.getOutputStream()) {
                        out.write(msg.toString().getBytes(StandardCharsets.UTF_8));
                    }
                    int code = c.getResponseCode();
                    try (InputStream in = code < 400 ? c.getInputStream() : c.getErrorStream()) {
                        if (in != null) while (in.read() != -1) { /* drain */ }
                    }
                    result = code < 300 ? "Test sent — it should arrive in ntfy within seconds"
                            : "ntfy answered HTTP " + code;
                } catch (Exception e) {
                    result = "Couldn't reach ntfy: " + e.getMessage();
                }
                final String text = result;
                ui.post(new Runnable() {
                    @Override
                    public void run() {
                        button.setEnabled(true);
                        Toast.makeText(MainActivity.this, text, Toast.LENGTH_LONG).show();
                    }
                });
            }
        }).start();
    }

    @Override
    protected void onResume() {
        // Coming back to the setup screen (e.g. after installing ntfy): refresh the status text.
        super.onResume();
        if (findViewById(R.id.status) != null) refreshStatus();
    }
}
