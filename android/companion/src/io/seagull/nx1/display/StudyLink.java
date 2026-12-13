package io.seagull.nx1.display;

import android.app.*;
import android.content.*;
import android.net.*;
import android.os.*;
import java.io.*;
import java.net.*;
import java.util.*;
import java.util.concurrent.*;
import javax.net.ssl.*;

/** Passive Android callbacks plus bounded, credential-free HTTPS checks. No network binding. */
public final class StudyLink extends Application {
    private static final String PRIMARY = io.seagull.nx1.config.PublicConfig.PHONE_SCHOOL_ENDPOINT;
    private static final String SECONDARY = "https://chatgpt.com/";
    private static final int NOTICE = 6713;
    private final LinkDecision decision = new LinkDecision();
    private final ExecutorService probes = Executors.newFixedThreadPool(2);
    private ConnectivityManager cm;
    private SharedPreferences prefs;
    private Handler worker;
    private Network current;
    private boolean blocked, pendingReport, busy, manualQueued;
    private volatile boolean watching;
    private volatile String summary = "正在读取系统网络";
    private long generation, lastAuto = -30000, ticket;
    private volatile long quietUntil;
    private String kind = "none";
    private final Runnable scheduled = () -> runCheck(false);
    private final Runnable loss = () -> {
        if (cm.getActiveNetwork() == null && prefs.getBoolean("enabled",true)) {
            summary = "系统没有可用网络，请检查移动数据和信号";
            if (!airplane()) incident("link_default_lost", "offline");
        }
    };

    @Override public void onCreate() {
        super.onCreate();
        prefs=getSharedPreferences("study_link",MODE_PRIVATE);
        cm=getSystemService(ConnectivityManager.class);
        HandlerThread thread=new HandlerThread("StudyLink",android.os.Process.THREAD_PRIORITY_BACKGROUND);
        thread.start();
        worker=new Handler(thread.getLooper());
        worker.post(this::configure);
        IntentFilter power=new IntentFilter(PowerManager.ACTION_DEVICE_IDLE_MODE_CHANGED);
        power.addAction(Intent.ACTION_SCREEN_ON);
        BroadcastReceiver resumed=new BroadcastReceiver(){
            @Override public void onReceive(Context context,Intent intent) {
                if (!watching || getSystemService(PowerManager.class).isDeviceIdleMode()) return;
                if (kind.startsWith("cell_") && SystemClock.elapsedRealtime()-lastAuto>=60000) schedule(5000);
            }
        };
        if (Build.VERSION.SDK_INT>=33) registerReceiver(resumed,power,null,worker,Context.RECEIVER_NOT_EXPORTED);
        else registerReceiver(resumed,power,null,worker);
    }

    private final ConnectivityManager.NetworkCallback callback = new ConnectivityManager.NetworkCallback() {
        @Override public void onAvailable(Network n) {
            if (!watching) return;
            worker.removeCallbacks(loss);
            change(n,"pending");
            blocked=false;
        }
        @Override public void onLost(Network n) {
            if (!watching || !n.equals(current)) return;
            change(null,"none");
            summary="正在等系统重新连接";
            worker.postDelayed(loss,20000);
        }
        @Override public void onCapabilitiesChanged(Network n,NetworkCapabilities caps) {
            if (!watching || !n.equals(current)) return;
            String route=route(caps);
            if (route.equals(kind)) return;
            change(n,route);
            summary=describe(caps);
            if (cell(caps) || prefs.getBoolean("fault",false)) schedule(7000);
        }
        @Override public void onBlockedStatusChanged(Network n,boolean value) {
            if (!watching || !n.equals(current) || value==blocked) return;
            blocked=value; generation++; decision.reset();
            if (value) {
                summary="系统已限制本应用联网";
                incident("link_system_blocked","policy");
            } else schedule(5000);
        }
    };

    private void configure() {
        if (watching) {
            watching=false;
            try { cm.unregisterNetworkCallback(callback); } catch (RuntimeException ignored) {}
        }
        change(null,"none"); blocked=false;
        worker.removeCallbacks(loss);
        if (!enabled()) { summary="自动检查已关闭"; return; }
        try { cm.registerDefaultNetworkCallback(callback,worker); watching=true; }
        catch (RuntimeException e) { summary="无法订阅网络变化，可手动检查"; }
    }
    private void change(Network n,String path) {
        current=n; kind=path; generation++; decision.reset();
        pendingReport=false;
        worker.removeCallbacks(scheduled);
    }
    private boolean airplane() {
        return android.provider.Settings.Global.getInt(getContentResolver(),"airplane_mode_on",0)==1;
    }
    boolean enabled() { return prefs.getBoolean("enabled",true); }
    void enable(boolean value) {
        prefs.edit().putBoolean("enabled",value).apply();
        worker.post(this::configure);
    }
    private void schedule(long ms) {
        worker.removeCallbacks(scheduled);
        if (enabled()) worker.postDelayed(scheduled,ms);
    }
    void manual() { worker.post(() -> runCheck(true)); }
    void pauseForReconnect(){
        quietUntil=SystemClock.elapsedRealtime()+30000;
        worker.post(()->{generation++; decision.reset();schedule(32000);});
    }
    void proxyReady(){quietUntil=0;manual();}
    private static boolean cell(NetworkCapabilities c) {
        return c!=null && c.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) &&
             !c.hasTransport(NetworkCapabilities.TRANSPORT_WIFI);
    }
    private static boolean vpn(NetworkCapabilities c) {
        return c!=null && c.hasTransport(NetworkCapabilities.TRANSPORT_VPN);
    }
    private static boolean valid(NetworkCapabilities c) {
        return c!=null && c.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED);
    }
    private static String route(NetworkCapabilities c) {
        if (c==null) return "none";
        return (cell(c)?"cell":c.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)?"wifi":"other")
            +(vpn(c)?"_vpn":"_direct")+(valid(c)?"_valid":"_unknown");
    }
    private static String describe(NetworkCapabilities c) {
        if (c==null) return "暂无默认网络";
        return (cell(c)?"移动数据":c.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)?"Wi-Fi":"其他网络")
            +(vpn(c)?" · VPN":"")+(valid(c)?" · 系统已验证":" · 系统未验证");
    }
    private String probe(String target) {
        HttpsURLConnection con=null;
        try {
            URL url=new URL(target);
            if (url.getHost().endsWith(".invalid")) return "unconfigured";
            con=(HttpsURLConnection)url.openConnection();
            con.setUseCaches(false); con.setConnectTimeout(3500); con.setReadTimeout(3500);
            con.setInstanceFollowRedirects(false); con.setRequestMethod("HEAD");
            con.setRequestProperty("Connection","close");
            int result=con.getResponseCode();
            // A challenge or method rejection proves HTTPS transport, never MCP authentication.
            return result>=100 && result<=599?"ok":"protocol";
        } catch (UnknownHostException e) {return "dns";}
          catch (SocketTimeoutException e) {return "timeout";}
          catch (SSLException e) {return "tls";}
          catch (NoRouteToHostException e) {return "route";}
          catch (ConnectException e) {return "connect";}
          catch (Exception e) {return "other";}
        finally { if (con!=null) con.disconnect(); }
    }

    private void runCheck(boolean manual) {
        if (!manual && !enabled()) return;
        if (SystemClock.elapsedRealtime()<quietUntil) {
            summary="正在等待 VPN 重连";
            schedule(31000);return;
        }
        if (!manual && getSystemService(PowerManager.class).isDeviceIdleMode()) {
            schedule(300000);return;
        }
        if (busy) { if (manual) manualQueued=true; else schedule(12000); return; }
        Network n=cm.getActiveNetwork();
        NetworkCapabilities caps=n==null?null:cm.getNetworkCapabilities(n);
        if (caps==null || n==null) {
            summary="暂无可用网络，请打开网络面板";
            if (manual && !airplane()) incident("link_default_lost","offline");
            return;
        }
        if (blocked || airplane() || caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_CAPTIVE_PORTAL) ||
                !caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)) {
            summary=describe(caps)+"\n请检查登录页面、流量限制或飞行模式"; return;
        }
        if (!manual && !cell(caps) && !prefs.getBoolean("fault",false)) return;
        long now=SystemClock.elapsedRealtime();
        if (!manual && !pendingReport && now-lastAuto<12000) {schedule(12500); return;}
        if (!manual) lastAuto=now;
        busy=true;
        String path=route(caps);
        long version=generation, id=++ticket;
        summary=describe(caps)+"\n正在检查服务连接…";
        Future<?> task=probes.submit(() -> {
            String primary=probe(PRIMARY);
            String second=(manual || !"ok".equals(primary)) && !"unconfigured".equals(primary)
                ? probe(SECONDARY):"skip";
            worker.post(() -> finish(id,version,n,path,primary,second,now,manual));
        });
        worker.postDelayed(() -> {
            if (id==ticket && busy) {
                task.cancel(true);
                // A blocked resolver/executor is not proof that two independent hosts failed.
                finish(id,version,n,path,"timeout","unknown",now,manual);
            }
        },16000);
    }
    private void finish(long id,long version,Network n,String path,String first,String second,long start,boolean manual) {
        if (!busy || id!=ticket) return;
        busy=false;
        if (manualQueued) {manualQueued=false;worker.post(this::manual);}
        NetworkCapabilities caps=cm.getNetworkCapabilities(n);
        if (version!=generation || !n.equals(cm.getActiveNetwork()) || !path.equals(route(caps)) || blocked ||
                SystemClock.elapsedRealtime()<quietUntil) {
            if (manual) {summary="网络刚刚切换，请重新检查";} return;
        }
        long now=SystemClock.elapsedRealtime();
        boolean portal=caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_CAPTIVE_PORTAL);
        boolean sameBoot=prefs.getInt("boot",-1)==boot();
        long last=sameBoot?prefs.getLong("report",-1):-1;
        String result=decision.evaluate(first,second,cell(caps),blocked,portal,now,last);
        String detail=describe(caps)+"\nMCP 站点"+label(first)
            +("skip".equals(second)?"":" · ChatGPT "+label(second))+"\n耗时 "+(now-start)+" 毫秒";
        summary=detail;
        prefs.edit().putString("last",path+" "+first+" "+second+" "+result+" "+(now-start)+"ms")
             .putLong("at",System.currentTimeMillis()).apply();
        boolean checking=pendingReport; pendingReport=false;
        if ("ok".equals(result)) {
            if (prefs.getBoolean("fault",false)) {
                event("link_path_recovered","https");
                prefs.edit().putBoolean("fault",false).apply();
                getSystemService(NotificationManager.class).cancel(NOTICE);
            }
            if (cell(caps)) schedule(300000);
            return;
        }
        if ("restricted".equals(result) || "unconfigured".equals(first)) return;
        if ("retry".equals(result) && !checking && enabled()) {
            summary=detail+"\n稍后会自动复查";
            schedule(15000); return;
        }
        String code="server_only".equals(result)?"link_mcp_unreachable":checking?"link_recheck_failed":
            "dns".equals(first)?"link_dns_failed":"timeout".equals(first)?"link_timeout":
            "tls".equals(first)?"link_tls_failed":"link_both_failed";
        incident(code,first);
        if ("report".equals(result) && enabled() && !checking && !airplane()
               && n.equals(current) && !getSystemService(PowerManager.class).isDeviceIdleMode()) {
            prefs.edit().putLong("report",now).putInt("boot",boot()).apply();
            try {
                cm.reportNetworkConnectivity(n,false);
                pendingReport=true; summary=detail+"\n已请求系统重检，稍后复查";
                schedule(18000); return;
            } catch (RuntimeException denied) { event("link_recheck_declined",first); }
        }
        summary=detail+"\n可以打开网络面板或检查 VPN";
        if (enabled() && cell(caps)) {
            if (!manual && !"server_only".equals(result)) notifyFailure();
            schedule(120000);
        }
    }
    private int boot(){return android.provider.Settings.Global.getInt(getContentResolver(),"boot_count",-1);}
    private static String label(String code) {
        switch(code){
          case "ok":return "可达"; case "dns":return "域名解析失败"; case "tls":return "证书连接失败";
          case "timeout":return "超时";case "unknown":return "未完成";case "unconfigured":return "未配置";
          default:return "连接失败";
        }
    }
    private void incident(String code,String phase) {
        long now=System.currentTimeMillis(), previous=prefs.getLong(code,0L);
        if (now>=previous && now-previous<600000 && prefs.getBoolean("fault",false)) return;
        prefs.edit().putBoolean("fault",true).putLong(code,now).apply();
        event(code,phase);
    }
    private void event(String code,String phase) {
        try {
            File root=new File(getFilesDir(),"study-link");
            if (!root.isDirectory() && !root.mkdir()) return;
            long now=System.currentTimeMillis();
            PowerManager p=getSystemService(PowerManager.class);
            ActivityManager.MemoryInfo mi=new ActivityManager.MemoryInfo();
            getSystemService(ActivityManager.class).getMemoryInfo(mi);
            String name=now+"-"+code+"-guard_"+kind+"_"+phase+
                "_p"+(p.isPowerSaveMode()?1:0)+"_t"+Math.min(6,Math.max(0,p.getCurrentThermalStatus()))+
                "_m"+(mi.lowMemory?1:0)+"_i"+(p.isDeviceIdleMode()?1:0)+".evt";
            new File(root,name).createNewFile();
            File[] files=root.listFiles((f,s)->s.matches("[0-9]{13}-link_[a-z0-9_-]+[.]evt"));
            if(files!=null) {
                Arrays.sort(files);
                for(int i=0;i<files.length;i++)
                    if(i<files.length-128 || Long.parseLong(files[i].getName().substring(0,13))<now-604800000L)
                        files[i].delete();
            }
        } catch(Exception ignored) {}
    }
    private void notifyFailure(){
        try {
            NotificationManager nm=getSystemService(NotificationManager.class);
            String channel="study_link";
            nm.createNotificationChannel(new NotificationChannel(channel,"上课网络异常",NotificationManager.IMPORTANCE_LOW));
            PendingIntent tap=PendingIntent.getActivity(this,0,new Intent(this,LinkActivity.class),
                PendingIntent.FLAG_IMMUTABLE|PendingIntent.FLAG_UPDATE_CURRENT);
            nm.notify(NOTICE,new Notification.Builder(this,channel).setSmallIcon(android.R.drawable.stat_notify_error)
                .setContentTitle("移动网络连续检查失败").setContentText("点此检查连接或打开系统网络面板")
                .setOnlyAlertOnce(true).setAutoCancel(true).setContentIntent(tap).build());
        } catch(RuntimeException ignored) {}
    }
    String status(){return summary;}
    public static final class Diagnostic extends BroadcastReceiver {
        @Override public void onReceive(Context context,Intent intent) {
            StudyLink app=(StudyLink)context.getApplicationContext();
            if ("check".equals(intent.getStringExtra("mode"))) app.manual();
            setResultData("watching="+app.watching+" enabled="+app.enabled()+" last="+app.prefs.getString("last","none")
                +" at="+app.prefs.getLong("at",0));
        }
    }
}
