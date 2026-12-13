package io.seagull.nx1.display;

import android.app.*;
import android.content.*;
import android.graphics.*;
import android.net.*;
import android.os.*;
import android.provider.Settings;
import android.view.*;
import android.widget.*;

/** Local actions only. No intent arguments are used. */
public final class LinkActivity extends Activity {
    private static final String PROXY="com.follow.clash";
    private StudyLink link;
    private ConnectivityManager cm;
    private TextView state,progress;
    private Button reconnect;
    private boolean resumed;
    private final Handler ui=new Handler(Looper.getMainLooper());
    private final Runnable refresh=new Runnable(){
        public void run(){
            if (!resumed) return;
            state.setText(link.status());
            boolean pending=getPreferences(0).getBoolean("pending",false);
            if (pending) {
                long elapsed=System.currentTimeMillis()-getPreferences(0).getLong("started",0);
                if (elapsed>=0 && elapsed<12000 && (elapsed<2000 || activeVpn())) {
                    progress.setText("正在等待 VPN 停止…");
                } else if (elapsed>=0 && elapsed<60000) {
                    startProxy();
                } else {
                    clearPending();
                    progress.setText("重连已过期，请检查 FlClash 是否开启。");
                }
            }
            reconnect.setEnabled(!getPreferences(0).getBoolean("pending",false));
            ui.postDelayed(this,900);
        }
    };
    private int dp(int n){return (int)(getResources().getDisplayMetrics().density*n+.5);}
    private TextView text(LinearLayout root,String content,int size){
        TextView t=new TextView(this); t.setText(content);t.setTextSize(size);
        t.setTextColor(Color.rgb(28,52,44));t.setPadding(0,dp(6),0,dp(6));root.addView(t);return t;
    }
    private Button button(LinearLayout root,String label,Runnable r){
        Button b=new Button(this);b.setText(label);b.setAllCaps(false);
        b.setOnClickListener(v->r.run());b.setFilterTouchesWhenObscured(true);
        root.addView(b,new LinearLayout.LayoutParams(-1,-2));return b;
    }
    @Override protected void onCreate(Bundle s){
        super.onCreate(s);link=(StudyLink)getApplication();
        cm=getSystemService(ConnectivityManager.class);
        ScrollView scroll=new ScrollView(this);
        LinearLayout root=new LinearLayout(this);root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(16),dp(16),dp(16),dp(20));scroll.addView(root);
        text(root,"上课网络",24).setTypeface(Typeface.DEFAULT_BOLD);
        state=text(root,link.status(),16);
        button(root,"检查连接",link::manual);
        reconnect=button(root,"启动或重连 FlClash",this::askReconnect);
        progress=text(root,"",14);
        button(root,"打开系统网络面板",()->{
            try{startActivity(new Intent(Settings.Panel.ACTION_INTERNET_CONNECTIVITY));}
            catch(ActivityNotFoundException e){startActivity(new Intent(Settings.ACTION_WIRELESS_SETTINGS));}
        });
        text(root,"如果移动数据也断了，可在系统面板里关闭再开启移动数据，然后回来检查连接。切换会短暂断网。",14);
        Switch auto=new Switch(this);auto.setText("移动网络自动检查");
        auto.setChecked(link.enabled());auto.setMinHeight(dp(52));
        auto.setOnCheckedChangeListener((b,v)->link.enable(v));root.addView(auto);
        text(root,"自动检查通过当前网络访问你的 MCP 站点。仅在失败或手动检查时也测试 ChatGPT 站点。连续失败会请求系统重检。站点可达只表示 HTTPS 有响应。",14);
        button(root,"返回",this::finish);setContentView(scroll);
    }
    @Override protected void onResume(){super.onResume();resumed=true;ui.post(refresh);}
    @Override protected void onPause(){resumed=false;ui.removeCallbacks(refresh);super.onPause();}
    private boolean activeVpn(){
        Network n=cm.getActiveNetwork();
        NetworkCapabilities c=n==null?null:cm.getNetworkCapabilities(n);
        return c!=null && c.hasTransport(NetworkCapabilities.TRANSPORT_VPN);
    }
    private Intent action(String name){return new Intent(PROXY+".action."+name).setPackage(PROXY);}
    private boolean supports(String name){return action(name).resolveActivity(getPackageManager())!=null;}
    private void askReconnect(){
        boolean running=activeVpn();
        if (!supports("START") || (running && !supports("STOP"))) {
            progress.setText("未找到 FlClash 快捷操作，请在原应用检查。");return;
        }
        new AlertDialog.Builder(this).setTitle(running?"重连 FlClash？":"启动 FlClash？")
          .setMessage(running?"仅在当前使用 FlClash 时继续。将短暂停止再启动 VPN，期间可能直连或中断字幕。请留在此页直到启动。":"将使用 FlClash 已保存的设置启动 VPN。")
          .setNegativeButton("取消",null).setPositiveButton(running?"重连":"启动",(d,w)->{
              if (!resumed || running!=activeVpn()){progress.setText("网络已变化，请重新检查。");return;}
              if (!running){startProxy();return;}
              if (!getPreferences(0).edit().putBoolean("pending",true).putLong("started",System.currentTimeMillis()).commit()) return;
              link.pauseForReconnect();
              reconnect.setEnabled(false);
              try{startActivity(action("STOP"));}catch(RuntimeException e){clearPending();progress.setText("无法请求停止，请打开 FlClash。");}
          }).show();
    }
    private void clearPending(){getPreferences(0).edit().putBoolean("pending",false).apply();}
    private void startProxy(){
        clearPending();
        try {
            startActivity(action("START"));
            progress.setText("已请求启动，等待 VPN 连接…");
            ui.postDelayed(()->{
                if(isDestroyed())return;
                if(activeVpn()){progress.setText("检测到 VPN，正在复查站点。");link.proxyReady();}
                else progress.setText("尚未检测到 VPN，请打开 FlClash 核对。");
            },7000);
        } catch(RuntimeException e){progress.setText("未能启动，请直接打开 FlClash。");}
    }
}
