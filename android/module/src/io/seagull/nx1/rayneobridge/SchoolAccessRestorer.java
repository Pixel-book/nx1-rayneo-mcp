package io.seagull.nx1.rayneobridge;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Bundle;
import android.util.Log;
import java.util.UUID;

public final class SchoolAccessRestorer extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        if (!Intent.ACTION_BOOT_COMPLETED.equals(intent.getAction())
                && !Intent.ACTION_MY_PACKAGE_REPLACED.equals(intent.getAction())) return;
        try {
            SchoolHostAccess.restore(context);
        } catch (SecurityException | IllegalStateException e) {
            Log.w("NX1School", "Host grant restoration unavailable");
        }
        try {
            VoiceObservationProvider.restoreHostVisibility(context);
        } catch (SecurityException | IllegalStateException e) {
            Log.w("NX1Voice", "Host visibility restoration unavailable");
        }
        Bundle report = new Bundle();
        report.putString("turn", UUID.randomUUID().toString().replace("-", "").substring(0, 16));
        report.putInt("sequence", 0);
        VoiceObservations.accept("module_ready", report);
    }
}
