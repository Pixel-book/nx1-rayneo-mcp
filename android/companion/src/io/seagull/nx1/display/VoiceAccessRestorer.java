package io.seagull.nx1.display;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.util.Log;

public final class VoiceAccessRestorer extends BroadcastReceiver {
    @Override public void onReceive(Context context,Intent intent) {
        if(intent==null)return;
        String action=intent.getAction();
        if(Intent.ACTION_PACKAGE_REPLACED.equals(action)){
            if(intent.getData()==null || !"package".equals(intent.getData().getScheme())
                    || !OfficialVoiceAccess.HOST.equals(intent.getData().getSchemeSpecificPart()))return;
        } else if(!Intent.ACTION_BOOT_COMPLETED.equals(action)&&!Intent.ACTION_MY_PACKAGE_REPLACED.equals(action))return;
        try{OfficialVoiceAccess.restore(context);}
        catch(SecurityException|IllegalStateException ignored){Log.w("NX1Voice","Host visibility restoration unavailable");}
    }
}
