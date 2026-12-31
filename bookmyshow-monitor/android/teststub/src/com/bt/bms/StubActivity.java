package com.bt.bms;

import android.app.Activity;
import android.os.Bundle;
import android.util.Log;
import android.widget.TextView;

/**
 * TEST ONLY stand-in for the BookMyShow app: shows and logs whatever link it was opened with,
 * so the emulator test can prove the companion passed the exact seat-layout URL.
 */
public class StubActivity extends Activity {
    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        String url = String.valueOf(getIntent().getData());
        Log.i("BmsStub", "opened with " + url);
        TextView t = new TextView(this);
        t.setText("BookMyShow stub\n\n" + url);
        t.setTextSize(18);
        t.setPadding(40, 120, 40, 40);
        setContentView(t);
    }
}
