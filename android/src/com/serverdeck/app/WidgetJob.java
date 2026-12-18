package com.serverdeck.app;

import android.app.job.JobParameters;
import android.app.job.JobService;

/** Refreshes the home-screen widget every 15 minutes (the shortest period Android allows). */
public class WidgetJob extends JobService {
    @Override
    public boolean onStartJob(JobParameters params) {
        new Thread(() -> {
            DeckWidget.refresh(getApplicationContext());
            jobFinished(params, false);
        }).start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        return true;
    }
}
