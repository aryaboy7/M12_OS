package com.m12os.m12os;

import android.app.Activity;
import android.app.ActivityManager;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.Process;
import android.os.SystemClock;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;
import java.util.List;

/**
 * Restarts the embedded Python interpreter via a short-lived, separate process.
 * Never clear app storage, force-stop the package, or start from the background.
 */
public final class M12RestartActivity extends Activity {
    private static final String OLD_PID = "m12_original_process";
    private static final long EXIT_TIMEOUT_MS = 3000;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private TextView status;
    private Button retry;
    private int oldPid;
    private boolean active;
    private boolean launchStarted;
    private long deadline;

    /** Called only from the foreground M12 PythonActivity/UI thread. */
    public static void requestRestart(Activity source) {
        if (source == null || source.isFinishing() || source.isDestroyed()) {
            throw new IllegalStateException("M12 OS is not in a restartable activity.");
        }
        Intent intent = new Intent(source, M12RestartActivity.class);
        intent.putExtra(OLD_PID, Process.myPid());
        // The manifest gives this helper its own task affinity, so CLEAR_TASK
        // applies to the helper's task, never the still-running main task.
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK);
        source.startActivity(intent);
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        oldPid = getIntent().getIntExtra(OLD_PID, -1);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setGravity(Gravity.CENTER);
        int pad = (int) (24 * getResources().getDisplayMetrics().density);
        layout.setPadding(pad, pad, pad, pad);
        status = new TextView(this);
        status.setTextSize(20);
        status.setGravity(Gravity.CENTER);
        status.setText("Restarting M12 OS…");
        layout.addView(status);
        retry = new Button(this);
        retry.setText("Retry restart");
        retry.setVisibility(View.GONE);
        retry.setOnClickListener(v -> beginRestart());
        layout.addView(retry);
        setContentView(layout);
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (focused && status != null && !active && !launchStarted
                && retry.getVisibility() != View.VISIBLE) {
            beginRestart();
        } else if (focused && active && !launchStarted) {
            handler.removeCallbacks(checkExit);
            handler.post(checkExit);
        }
    }

    private ActivityManager.RunningAppProcessInfo originalProcess() {
        ActivityManager manager = (ActivityManager) getSystemService(Context.ACTIVITY_SERVICE);
        List<ActivityManager.RunningAppProcessInfo> processes =
                manager == null ? null : manager.getRunningAppProcesses();
        if (processes == null) {
            throw new IllegalStateException("Android did not return the running process list.");
        }
        for (ActivityManager.RunningAppProcessInfo item : processes) {
            // Match both app UID and the original main process. A stale/reused
            // numeric PID must never be used to stop an unrelated process.
            if (item.pid == oldPid && item.uid == Process.myUid()
                    && getApplicationInfo().processName.equals(item.processName)) {
                return item;
            }
        }
        return null;
    }

    private void beginRestart() {
        if (!hasWindowFocus() || isFinishing() || launchStarted || active) {
            return;
        }
        retry.setVisibility(View.GONE);
        status.setText("Restarting M12 OS…");
        if (oldPid <= 0 || oldPid == Process.myPid()) {
            failed("The original M12 OS process could not be identified.");
            return;
        }
        try {
            // Only this visible helper (in :m12_restart) stops the old main
            // process. It remains alive to launch the new interpreter.
            if (originalProcess() != null) {
                Process.killProcess(oldPid);
            }
            active = true;
            deadline = SystemClock.elapsedRealtime() + EXIT_TIMEOUT_MS;
            handler.post(checkExit);
        } catch (Exception error) {
            failed("Could not stop M12 OS safely.");
        }
    }

    private final Runnable checkExit = new Runnable() {
        @Override public void run() {
            if (!active || isFinishing() || launchStarted || !hasWindowFocus()) {
                return;
            }
            try {
                // Wait for the previous interpreter to disappear before
                // requesting the launcher activity in a different task.
                if (originalProcess() == null) {
                    launchMain();
                } else if (SystemClock.elapsedRealtime() >= deadline) {
                    failed("M12 OS did not finish stopping.");
                } else {
                    handler.postDelayed(this, 100);
                }
            } catch (Exception error) {
                failed("Could not verify that M12 OS stopped.");
            }
        }
    };

    private void launchMain() {
        Intent launcher = getPackageManager().getLaunchIntentForPackage(getPackageName());
        if (launcher == null || launcher.getComponent() == null
                || !getPackageName().equals(launcher.getComponent().getPackageName())) {
            failed("Could not find the M12 OS launcher.");
            return;
        }
        try {
            launcher.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK);
            launchStarted = true;
            startActivity(launcher);
            active = false;
            finishAndRemoveTask();
        } catch (Exception error) {
            launchStarted = false;
            failed("Android could not reopen M12 OS.");
        }
    }

    private void failed(String error) {
        active = false;
        handler.removeCallbacks(checkExit);
        status.setText(error + "\nTap Retry restart, or open M12 OS from your home screen.");
        retry.setVisibility(View.VISIBLE);
    }

    @Override protected void onDestroy() {
        handler.removeCallbacks(checkExit);
        super.onDestroy();
    }
}
