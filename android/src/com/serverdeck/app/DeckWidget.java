package com.serverdeck.app;

import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.view.View;
import android.widget.RemoteViews;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.text.DateFormat;
import java.util.Date;

/**
 * Home-screen widget: the PC's CPU and memory, and each game server that is on - a coloured dot, players
 * and fps - with only a small caution icon for warnings (tap to open the app for the reasons).
 * Updates every 15 minutes (JobScheduler), when the app is left, and with the refresh button.
 * Uses the app's own login (the session cookie MainActivity saves) against GET /api/widget.
 */
public class DeckWidget extends AppWidgetProvider {
    static final String REFRESH = "com.serverdeck.app.REFRESH";
    static final int JOB_ID = 1;
    static final int[] ROW = {R.id.r0, R.id.r1, R.id.r2, R.id.r3, R.id.r4, R.id.r5};
    static final int[] DOT = {R.id.d0, R.id.d1, R.id.d2, R.id.d3, R.id.d4, R.id.d5};
    static final int[] NAME = {R.id.n0, R.id.n1, R.id.n2, R.id.n3, R.id.n4, R.id.n5};
    static final int[] STAT = {R.id.s0, R.id.s1, R.id.s2, R.id.s3, R.id.s4, R.id.s5};
    static final int[] WARN = {R.id.w0, R.id.w1, R.id.w2, R.id.w3, R.id.w4, R.id.w5};

    @Override
    public void onUpdate(Context ctx, AppWidgetManager mgr, int[] ids) {
        schedule(ctx);
        refreshAsync(ctx, goAsync());
    }

    @Override
    public void onEnabled(Context ctx) {
        schedule(ctx);
    }

    @Override
    public void onDisabled(Context ctx) {
        ctx.getSystemService(JobScheduler.class).cancel(JOB_ID);
    }

    @Override
    public void onReceive(Context ctx, Intent intent) {
        super.onReceive(ctx, intent);
        if (REFRESH.equals(intent.getAction())) refreshAsync(ctx, goAsync());
    }

    static void schedule(Context ctx) {
        JobScheduler js = ctx.getSystemService(JobScheduler.class);
        if (js.getPendingJob(JOB_ID) != null) return;
        js.schedule(new JobInfo.Builder(JOB_ID, new ComponentName(ctx, WidgetJob.class))
                .setPeriodic(15 * 60 * 1000L)
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPersisted(true)
                .build());
    }

    /** Ask the widget(s) to refresh soon - e.g. right after logging in in the app. */
    static void poke(Context ctx) {
        ctx.sendBroadcast(new Intent(ctx, DeckWidget.class).setAction(REFRESH));
    }

    static void refreshAsync(Context ctx, PendingResult pending) {
        Context app = ctx.getApplicationContext();
        new Thread(() -> {
            try {
                refresh(app);
            } finally {
                if (pending != null) pending.finish();
            }
        }).start();
    }

    static void refresh(Context ctx) {
        AppWidgetManager mgr = AppWidgetManager.getInstance(ctx);
        ComponentName me = new ComponentName(ctx, DeckWidget.class);
        if (mgr.getAppWidgetIds(me).length == 0) return;
        RemoteViews v = new RemoteViews(ctx.getPackageName(), R.layout.widget);
        v.setOnClickPendingIntent(R.id.root, PendingIntent.getActivity(ctx, 0,
                new Intent(ctx, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT));
        v.setOnClickPendingIntent(R.id.refresh, PendingIntent.getBroadcast(ctx, 1,
                new Intent(ctx, DeckWidget.class).setAction(REFRESH),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT));
        v.setTextViewText(R.id.time, DateFormat.getTimeInstance(DateFormat.SHORT).format(new Date()));
        try {
            render(v, fetch(ctx));
        } catch (NotLoggedIn e) {
            message(v, "Open ServerDeck and log in");
        } catch (Exception e) {
            message(v, "Can't reach the PC");
        }
        mgr.updateAppWidget(me, v);
    }

    static class NotLoggedIn extends Exception {
    }

    static JSONObject fetch(Context ctx) throws Exception {
        SharedPreferences p = ctx.getSharedPreferences("deck", Context.MODE_PRIVATE);
        String base = MainActivity.baseUrl(p);
        String cookie = p.getString("cookie", "");
        if (base.isEmpty() || cookie.isEmpty()) throw new NotLoggedIn();
        HttpURLConnection c = (HttpURLConnection) new URL(base + "api/widget").openConnection();
        c.setConnectTimeout(10000);
        c.setReadTimeout(15000);
        c.setInstanceFollowRedirects(false);
        c.setRequestProperty("Cookie", cookie);
        c.setRequestProperty("User-Agent", "ServerDeckApp/1 widget");
        try {
            int code = c.getResponseCode();
            if (code == 401 || code == 302) throw new NotLoggedIn();
            if (code != 200) throw new Exception("HTTP " + code);
            try (InputStream in = c.getInputStream()) {
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                byte[] buf = new byte[8192];
                for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
                return new JSONObject(out.toString("UTF-8"));
            }
        } finally {
            c.disconnect();
        }
    }

    static void message(RemoteViews v, String text) {
        v.setTextViewText(R.id.pc, "ServerDeck");
        v.setViewVisibility(R.id.pcwarn, View.GONE);
        v.setTextViewText(R.id.msg, text);
        v.setViewVisibility(R.id.msg, View.VISIBLE);
        for (int r : ROW) v.setViewVisibility(r, View.GONE);
    }

    static void render(RemoteViews v, JSONObject d) throws Exception {
        JSONObject pc = d.getJSONObject("pc");
        v.setTextViewText(R.id.pc, pc.getString("text"));
        v.setViewVisibility(R.id.pcwarn, pc.optBoolean("warn") ? View.VISIBLE : View.GONE);
        JSONArray rows = d.getJSONArray("servers");
        if (rows.length() == 0) {
            v.setTextViewText(R.id.msg, "No servers are on");
            v.setViewVisibility(R.id.msg, View.VISIBLE);
        } else {
            v.setViewVisibility(R.id.msg, View.GONE);
        }
        for (int i = 0; i < ROW.length; i++) {
            if (i >= rows.length()) {
                v.setViewVisibility(ROW[i], View.GONE);
                continue;
            }
            JSONObject r = rows.getJSONObject(i);
            v.setViewVisibility(ROW[i], View.VISIBLE);
            v.setTextColor(DOT[i], color(r.optString("dot")));
            v.setTextViewText(NAME[i], r.optString("name"));
            v.setTextViewText(STAT[i], r.optString("text"));
            v.setViewVisibility(WARN[i], r.optBoolean("warn") ? View.VISIBLE : View.GONE);
        }
    }

    static int color(String dot) {
        switch (dot) {
            case "ok": return 0xff3ccf7e;
            case "warn":
            case "busy": return 0xfff0b04a;
            case "bad": return 0xffff6b6b;
            default: return 0xff7b8496;
        }
    }
}
