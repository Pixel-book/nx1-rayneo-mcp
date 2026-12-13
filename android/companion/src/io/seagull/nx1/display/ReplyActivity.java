package io.seagull.nx1.display;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.NotificationManager;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.Bundle;
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.text.Editable;
import android.text.InputFilter;
import android.text.InputType;
import android.text.TextUtils;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.text.DateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Collections;
import java.net.URI;

public final class ReplyActivity extends Activity {
    private static final int INK = Color.rgb(23, 40, 31), MUTED = Color.rgb(71, 90, 78);
    private static final int GREEN = Color.rgb(23, 100, 77), SOFT = Color.rgb(226, 238, 228);
    private static final int BG = Color.rgb(246, 248, 244);
    private static final int MIC_PERMISSION = 45;
    private static final int NOTICE_PERMISSION = 46;
    private static final int SUMMARY_PERMISSION = 47;
    private int pendingSummary = -1;
    private TextView summaryState;
    private SharedPreferences prefs;
    private LinearLayout content;
    private String page = "inbox", activePeer = "", micPeer = "";
    private EditText editor;
    private TextView voiceHint;
    private TextView noticeState;
    private SpeechRecognizer speech;
    private boolean demo = true;
    private String account = ReplyInbox.DEMO;
    private List<ReplyInbox.Message> received = Collections.emptyList();
    private boolean complete, loaded;
    private boolean resumed;
    private String reopenAccount = "";
    private String syncMessage = "";
    private int generation;
    private WechatInbox wechat;
    private WechatInbox voiceWechat;
    private boolean working, authorizing, revoking, modelRunning;
    private boolean voiceAuthorizing, voiceRevoking;
    private int wechatEpoch;
    private List<ReplyInbox.Message> waiting() {
        if (!demo) return ReplyInbox.waiting(received);
        List<ReplyInbox.Message> events = new ArrayList<>(ReplyInbox.samples());
        for (ReplyInbox.Message item : ReplyInbox.waiting(ReplyInbox.samples())) {
            if (prefs.getBoolean("demo.answered." + item.peer, false)) {
                events.add(new ReplyInbox.Message(item.peer, item.label, "", item.time + 1, item.sequence + 1, true, true));
            }
        }
        return ReplyInbox.waiting(events);
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        try { OfficialVoiceAccess.restore(this); }
        catch (SecurityException | IllegalStateException unavailable) {
            android.util.Log.w("NX1Voice", "voice_provider_visibility_unavailable");
        }
        prefs = getSharedPreferences("reply_extension", MODE_PRIVATE);
        wechat = new WechatInbox(getApplicationContext());
        voiceWechat = WechatInbox.voice(getApplicationContext());
        boolean forceDemo = getIntent().getBooleanExtra("demo", false);
        demo = forceDemo || !wechat.isAuthorized() || (state != null && state.getBoolean("demo", false));
        if (state != null && "settings".equals(state.getString("page"))) showSettings();
        else if (state != null && demo && "draft".equals(state.getString("page"))) openDraft(state.getString("peer", ""));
        else if (!demo) {
            reopenAccount = state == null ? "" : state.getString("account", "");
            loadWechat(state == null ? "" : state.getString("peer", ""));
        }
        else showInbox();
    }

    @Override public void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        state.putString("page", page);
        state.putString("peer", activePeer);
        state.putBoolean("demo", demo);
        state.putString("account", account);
    }

    private int dp(int value) { return Math.round(value * getResources().getDisplayMetrics().density); }

    private GradientDrawable rounded(int color, int radius) {
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(color);
        shape.setCornerRadius(dp(radius));
        return shape;
    }

    private void startPage(String key) {
        stopSpeech();
        generation++;
        page = key;
        activePeer = "";
        micPeer = "";
        editor = null;
        voiceHint = null;
        noticeState = null;
        summaryState = null;
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(BG);
        content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(16), dp(12), dp(16), dp(20));
        content.setFocusableInTouchMode(true);
        scroll.addView(content);
        setContentView(scroll);
    }

    private TextView label(String text, int size, int color, boolean bold) {
        TextView view = new TextView(this);
        view.setText(text);
        view.setTextSize(size);
        view.setTextColor(color);
        if (bold) view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        return view;
    }

    private void add(View view, int top) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = dp(top);
        content.addView(view, lp);
    }

    private Button button(String text, Runnable action, boolean primary) {
        Button result = new Button(this);
        result.setText(text);
        result.setAllCaps(false);
        result.setTextSize(15);
        result.setMinHeight(dp(48));
        result.setMinimumHeight(dp(48));
        result.setTextColor(primary ? Color.WHITE : GREEN);
        result.setBackground(rounded(primary ? GREEN : SOFT, 11));
        result.setPadding(dp(10), dp(7), dp(10), dp(7));
        result.setOnClickListener(v -> action.run());
        return result;
    }

    private void header(String title, String actionName, Runnable action) {
        LinearLayout row = new LinearLayout(this);
        row.setGravity(Gravity.CENTER_VERTICAL);
        TextView heading = label(title, 25, INK, true);
        heading.setAccessibilityHeading(true);
        row.addView(heading, new LinearLayout.LayoutParams(0, -2, 1));
        row.addView(button(actionName, action, false), new LinearLayout.LayoutParams(-2, -2));
        add(row, 0);
    }

    private void showInbox() {
        startPage("inbox");
        header("待回复", "连接", this::showSettings);
        add(button("上课网络 · 检查与重连", () -> startActivity(new android.content.Intent(this, LinkActivity.class)), false), 8);
        add(label(WechatWritePolicy.NOTICE, 14, MUTED, false), 8);
        add(button("查微信 · 找联系人", this::showQuickQuery, false), 10);
        List<ReplyInbox.Message> waiting = waiting();
        String scope = demo ? "演示会话 · " : complete ? "微信 · " : "本次已查到 ";
        if (demo || loaded) add(label(!demo && waiting.isEmpty() ? "所选会话中未查到待回复" : scope + waiting.size() + " 人待回复", 16, MUTED, false), 16);
        if (!demo && !syncMessage.isEmpty()) add(label(syncMessage, 14, MUTED, false), 8);
        for (ReplyInbox.Message item : waiting) {
            LinearLayout row = new LinearLayout(this);
            row.setBackground(rounded(Color.WHITE, 12));
            row.setPadding(dp(12), dp(9), dp(12), dp(9));
            row.setMinimumHeight(dp(54));
            row.setGravity(Gravity.CENTER_VERTICAL);
            TextView name = label(item.label, 18, INK, true);
            name.setSingleLine(true);
            name.setEllipsize(TextUtils.TruncateAt.END);
            row.addView(name, new LinearLayout.LayoutParams(0, -2, 1));
            boolean draft = !prefs.getString(ReplyInbox.draftKey(account, item.peer), "").isEmpty();
            String clock = DateFormat.getTimeInstance(DateFormat.SHORT).format(new Date(item.time));
            row.addView(label((draft ? "草稿 · " : "") + clock, 13, MUTED, false));
            row.setContentDescription(item.label + (draft ? "，已有草稿" : "") + "，打开会话");
            row.setFocusable(true);
            row.setOnClickListener(v -> openDraft(item.peer));
            add(row, 8);
        }
        if (waiting.isEmpty() && demo) add(label("演示会话都已回复。", 17, INK, false), 12);
        if (demo || loaded) {
            add(button("显示摘要通知", this::requestSummary, true), 12);
            summaryState = label("", 14, MUTED, false);
            summaryState.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
            summaryState.setVisibility(View.GONE);
            add(summaryState, 4);
        }
        inboxActions();
    }

    private void requestSummary() {
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            pendingSummary = generation;
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, SUMMARY_PERMISSION);
        } else postSummary();
    }

    private void postSummary() {
        if (summaryState == null || !(demo || loaded) || !"inbox".equals(page)) return;
        boolean posted = ReplySummaryNotice.post(this, new ReplySummary(waiting(), demo, demo || complete));
        summaryState.setText(posted ? "已提交通知到手机。眼镜是否显示取决于雷鸟官方通知转发设置。" : "通知未开启。请在系统设置中允许「雷鸟扩展」及「待回复摘要」通知。");
        summaryState.setVisibility(View.VISIBLE);
    }

    private void inboxActions() {
        if (demo) {
            if (wechat.isAuthorized()) add(button("查看微信待回复", () -> loadWechat(""), false), 12);
            else add(button("连接我的微信", this::showSettings, false), 12);
        } else {
            Button refresh = button("刷新待回复", () -> loadWechat(""), false);
            refresh.setEnabled(!working);
            add(refresh, 12);
            add(button("查看演示会话", this::switchToDemo, false), 8);
        }
    }

    private void switchToDemo() {
        wechatEpoch++;
        demo = true;
        working = false;
        loaded = false;
        received = Collections.emptyList();
        account = ReplyInbox.DEMO;
        showInbox();
    }

    private void loadWechat(String reopenPeer) {
        final int request = ++wechatEpoch;
        working = true;
        demo = false;
        loaded = false;
        received = Collections.emptyList();
        syncMessage = "正在查询已授权的微信私聊…";
        showInbox();
        wechat.load(result -> {
            if (isFinishing() || isDestroyed() || request != wechatEpoch) return;
            working = false;
            if (result.error != null && !result.error.isEmpty()) {
                syncMessage = result.error;
            } else if (result.accountScope == null || result.accountScope.isEmpty() || result.messages == null) {
                syncMessage = "无法确认本次微信账号，请重新连接。";
            } else {
                account = "wechat:" + result.accountScope;
                received = new ArrayList<>(result.messages);
                complete = result.complete;
                loaded = true;
                syncMessage = complete ? "这里只看已开启监听的私聊。更多消息可用上方「查微信」。" : "仅显示本次核实的会话，可能还有其他待回复。";
            }
            if ("inbox".equals(page)) {
                if (loaded && !reopenPeer.isEmpty() && account.equals(reopenAccount)) openDraft(reopenPeer); else showInbox();
            }
        });
    }

    private void openDraft(String peer) {
        ReplyInbox.Message selected = null;
        for (ReplyInbox.Message msg : waiting()) if (msg.peer.equals(peer)) selected = msg;
        if (selected == null) { showInbox(); return; }
        startPage("draft");
        activePeer = peer;
        header("回复草稿", "返回", this::showInbox);
        add(label((demo ? "演示 · " : "微信 · ") + selected.label, 19, INK, true), 15);
        TextView incoming = label(selected.text, 16, INK, false);
        incoming.setBackground(rounded(Color.WHITE, 10));
        incoming.setPadding(dp(12), dp(12), dp(12), dp(12));
        add(incoming, 8);
        final String key = ReplyInbox.draftKey(account, peer);
        editor = new EditText(this);
        editor.setHint("写给" + selected.label + "的回复");
        editor.setContentDescription("回复草稿输入框");
        editor.setTextSize(17);
        editor.setGravity(Gravity.TOP | Gravity.START);
        editor.setMinLines(3);
        editor.setMaxLines(8);
        editor.setPadding(dp(11), dp(10), dp(11), dp(10));
        editor.setBackground(rounded(Color.WHITE, 10));
        editor.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE);
        editor.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        editor.setImeOptions(EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING);
        editor.setFilters(new InputFilter[]{new InputFilter.LengthFilter(4000)});
        editor.setText(prefs.getString(key, ""));
        editor.setSelection(editor.length());
        editor.addTextChangedListener(new TextWatcher() {
            public void beforeTextChanged(CharSequence s, int st, int count, int after) {}
            public void onTextChanged(CharSequence s, int st, int before, int count) {
                SharedPreferences.Editor update = prefs.edit();
                if (s.length() == 0) update.remove(key); else update.putString(key, s.toString());
                update.apply();
            }
            public void afterTextChanged(Editable e) {}
        });
        add(editor, 12);
        add(button("插入常用回复", () -> {
            final String[] replies = {"收到，我稍后回复你。", "我先核对一下，再告诉你。", "可以再说具体一点吗？"};
            new AlertDialog.Builder(this).setTitle("选择回复内容")
                    .setItems(replies, (dialog, index) -> insertInDraft(replies[index])).show();
        }, false), 8);
        if (demo) {
            final String sampleText = selected.text;
            add(button("用自有模型拟稿", () -> modelDraft(peer, sampleText), false), 8);
        }
        add(button("语音输入", this::voice, false), 8);
        voiceHint = label(demo ? "草稿自动保存在本机。演示会话不会发送消息。" : "学习稳定版仅保留本机草稿，微信发送已关闭。", 14, MUTED, false);
        voiceHint.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        add(voiceHint, 8);
        if (demo) add(button("模拟本人已回复", () -> {
            prefs.edit().putBoolean("demo.answered." + peer, true).apply();
            showInbox();
        }, false), 16);
    }

    private void insertInDraft(String words) {
        int start = Math.max(0, editor.getSelectionStart()), end = Math.max(0, editor.getSelectionEnd());
        editor.getText().replace(Math.min(start, end), Math.max(start, end), words);
    }

    private void modelDraft(String peer, String sampleText) {
        if (modelRunning) {
            voiceHint.setText("上一条拟稿请求正在处理，请稍候。");
            return;
        }
        final String url = prefs.getString("model.url", ""), model = prefs.getString("model.name", "");
        if (url.isEmpty() || model.isEmpty()) {
            voiceHint.setText("先在「连接」中保存模型地址和模型名称。");
            return;
        }
        final String host;
        try { host = URI.create(ServiceAddress.parse(url)).getRawAuthority(); }
        catch (IllegalArgumentException e) { voiceHint.setText(e.getMessage()); return; }
        EditText key = new EditText(this);
        key.setSingleLine(true);
        key.setHint("本次 API Key（服务要求时填写）");
        key.setTextSize(14);
        key.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        key.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        key.setSaveEnabled(false);
        new AlertDialog.Builder(this).setTitle("使用自己的模型服务？")
                .setMessage("本次将这条演示消息发给 " + host + "。服务按你自己的账户规则计费。")
                .setView(key).setNegativeButton("取消", null).setPositiveButton("生成草稿", (d, w) -> {
                    if (modelRunning) return;
                    modelRunning = true;
                    final String secret = key.getText().toString();
                    key.setText("");
                    final int request = ++generation;
                    voiceHint.setText("正在生成演示草稿…");
                    new Thread(() -> {
                        try {
                            final String result = OwnModelClient.draft(url, model, secret, sampleText);
                            runOnUiThread(() -> {
                                modelRunning = false;
                                if (!sameModelRequest(request, peer)) return;
                                voiceHint.setText("模型已返回，请决定是否替换当前草稿。");
                                new AlertDialog.Builder(this).setTitle("生成的回复").setMessage(result)
                                        .setNegativeButton("保留原稿", null).setPositiveButton("采用这版", (dialog, which) -> {
                                            if (!sameModelRequest(request, peer)) return;
                                            editor.setText(result);
                                            editor.setSelection(editor.length());
                                        }).show();
                            });
                        } catch (Exception error) {
                            String detail = error.getMessage();
                            final String feedback = detail != null && detail.matches("模型服务返回 HTTP [0-9]{3}")
                                    ? detail : "服务未返回可用草稿，请核对地址、模型名和本次凭据。";
                            runOnUiThread(() -> {
                                modelRunning = false;
                                if (sameModelRequest(request, peer)) voiceHint.setText(feedback);
                            });
                        }
                    }, "extension-model").start();
                }).show();
    }

    private boolean sameModelRequest(int request, String peer) {
        return resumed && !isDestroyed() && !isFinishing() && generation == request && demo && activePeer.equals(peer);
    }

    private void voice() {
        if (Build.VERSION.SDK_INT < 31 || !SpeechRecognizer.isOnDeviceRecognitionAvailable(this)) {
            voiceHint.setText("这台手机没有可用的本机语音识别，请使用系统键盘输入。");
            editor.requestFocus();
            getSystemService(InputMethodManager.class).showSoftInput(editor, InputMethodManager.SHOW_IMPLICIT);
            return;
        }
        if (speech != null) { speech.stopListening(); return; }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            micPeer = activePeer;
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, MIC_PERMISSION);
            return;
        }
        listen(activePeer);
    }

    @Override public void onRequestPermissionsResult(int request, String[] permissions, int[] grants) {
        super.onRequestPermissionsResult(request, permissions, grants);
        if (request == SUMMARY_PERMISSION) {
            if (pendingSummary == generation) postSummary();
            pendingSummary = -1;
            return;
        }
        if (request == NOTICE_PERMISSION) { updateNoticeStatus(); return; }
        if (request != MIC_PERMISSION || !("draft".equals(page) || "query".equals(page)) || !activePeer.equals(micPeer)) return;
        if (grants.length > 0 && grants[0] == PackageManager.PERMISSION_GRANTED) listen(activePeer);
        else voiceHint.setText("麦克风权限未开启，仍可使用系统键盘。");
    }

    private void listen(final String peer) {
        try {
            final SpeechRecognizer current = SpeechRecognizer.createOnDeviceSpeechRecognizer(this);
            speech = current;
            current.setRecognitionListener(new RecognitionListener() {
                public void onReadyForSpeech(Bundle p) {}
                public void onBeginningOfSpeech() {}
                public void onRmsChanged(float rms) {}
                public void onBufferReceived(byte[] buffer) {}
                public void onEndOfSpeech() {}
                public void onPartialResults(Bundle p) {}
                public void onEvent(int type, Bundle p) {}
                public void onError(int error) {
                    if (speech != current || !activePeer.equals(peer)) return;
                    stopSpeech();
                    voiceHint.setText("本次语音未识别，请重试或使用系统键盘。");
                }
                public void onResults(Bundle data) {
                    if (speech != current || !activePeer.equals(peer)) return;
                    ArrayList<String> words = data == null ? null : data.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
                    stopSpeech();
                    if (words == null || words.isEmpty() || words.get(0).isEmpty()) {
                        voiceHint.setText("没有识别到文字，请重试或使用系统键盘。");
                        return;
                    }
                    if ("query".equals(page)) {
                        editor.setText(words.get(0));
                        runQuery();
                        return;
                    }
                    insertInDraft(words.get(0));
                    voiceHint.setText("语音文字已写入当前草稿。");
                }
            });
            Intent request = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
            request.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
            current.startListening(request);
            voiceHint.setText("请说出回复，再点一次「语音输入」可结束。");
        } catch (RuntimeException unavailable) {
            stopSpeech();
            voiceHint.setText("本机语音暂不可用，请使用系统键盘。");
        }
    }

    private void stopSpeech() {
        if (speech == null) return;
        SpeechRecognizer current = speech;
        speech = null;
        current.destroy();
    }

    @Override protected void onStop() {
        stopSpeech();
        super.onStop();
    }

    @Override public void onBackPressed() {
        if (!"inbox".equals(page)) showInbox(); else super.onBackPressed();
    }

    private boolean checking;
    private void showQuickQuery() {
        startPage("query");
        header("查微信", "返回", this::showInbox);
        add(label("使用语音微信授权。这里只查询，提到发消息也只查收件人。",14,MUTED,false),10);
        if(!voiceWechat.isAuthorized()) {
            add(label("本机没有保存语音微信授权。微信只读授权与它分开管理。",16,INK,false),14);
            add(button("管理连接",this::showSettings,true),10);
            return;
        }
        editor=new EditText(this);
        editor.setSingleLine(true);
        editor.setHint("例如，找一下微信联系人小林");
        editor.setTextSize(16);
        editor.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        editor.setImeOptions(EditorInfo.IME_ACTION_SEARCH | EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING);
        editor.setFilters(new InputFilter[]{new InputFilter.LengthFilter(256)});
        editor.setOnEditorActionListener((v,key,event)->{if(key!=EditorInfo.IME_ACTION_SEARCH)return false;runQuery();return true;});
        editor.addTextChangedListener(new TextWatcher(){
            public void beforeTextChanged(CharSequence c,int i,int l,int a){}
            public void onTextChanged(CharSequence c,int i,int p,int n){
                if(voiceHint!=null)voiceHint.setText("");
                querySerial++;
            }
            public void afterTextChanged(Editable e){}
        });
        add(editor,12);
        add(button("查询",this::runQuery,true),6);
        add(button("语音查询",this::voice,false),6);
        voiceHint=label("",16,INK,false);
        voiceHint.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        add(voiceHint,10);
        for(String sample:new String[]{"我有哪些微信等着回复？","最近谁找我了？","微信现在有没有连上？"})
            add(button(sample,()->{editor.setText(sample);runQuery();},false),6);
    }
    private long querySerial;
    private void runQuery() {
        if(!"query".equals(page) || editor==null || voiceHint==null)return;
        stopSpeech();
        if(checking){voiceHint.setText("上次查询还在进行，稍后再试。");return;}
        WechatQuery command=WechatQuery.parse(editor.getText().toString());
        if(command.kind==WechatQuery.Kind.UNCLEAR) {
            voiceHint.setText("可以问谁还等我回复，或说「找联系人」加名字或尾号。");
            return;
        }
        getSystemService(InputMethodManager.class).hideSoftInputFromWindow(editor.getWindowToken(),0);
        voiceHint.setText(command.kind==WechatQuery.Kind.CONTACT?"正在找「"+command.name+"」…":"正在核对微信…");
        final int screen=generation;
        final long request=++querySerial;
        checking=true;
        new Thread(()->{
            String result;
            try {
                org.json.JSONObject data=voiceWechat.withVoiceTools(command::read,16500);
                result=data.getString("display_text");
                if(data.optBoolean("partial") && data.optJSONArray("items")!=null && data.getJSONArray("items").length()==0)
                    result="这次查询未完成，请稍后再试。";
                else if(command.kind==WechatQuery.Kind.CONTACT)
                    result=result.replace("请确认联系人：","相近联系人：")+"\n没有发送消息。";
            } catch(Exception error){result=WechatInbox.failureMessage(error);}
            final String text=result;
            runOnUiThread(()->{
                checking=false;
                if(!isFinishing() && !isDestroyed() && screen==generation && request==querySerial && voiceHint!=null)
                    voiceHint.setText(voiceWechat.isAuthorized()?text:"语音微信未授权或授权已失效，请到「连接」查看。");
            });
        },"nx1-wechat-query").start();
    }

    private void showSettings() {
        startPage("settings");
        header("连接", "返回", this::showInbox);
        add(label(OfficialVoiceAccess.verifiedUid(this)>=0
                ?"雷鸟 App 版本和签名已核对。眼镜语音是否可用还需单独验证。"
                :"雷鸟 App 版本或签名未通过核对。手机查询仍可单独使用。",14,MUTED,false),10);
        voiceWechatSettings();
        if(voiceWechat.isAuthorized())add(button("检查微信连接和联系人",this::showQuickQuery,false),8);
        wechatSettings();
        add(label("模型服务", 19, INK, true), 18);
        add(label("使用你自己的兼容接口，仅可给演示消息拟稿。万事屋的后台模型目前处理固定任务。", 14, MUTED, false), 4);
        EditText model = setting("完整 HTTPS chat/completions 地址", "model.url", true);
        EditText modelId = setting("服务提供的模型名称", "model.name", false);
        add(label("MCP 工具服务", 19, INK, true), 16);
        add(label("自定义地址可单独保存，通用 MCP 尚未连接。下面的微信有自己的授权。", 14, MUTED, false), 4);
        EditText mcp = setting("MCP HTTPS 地址", "mcp.url", true);
        TextView feedback = label("", 14, GREEN, false);
        feedback.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        add(button("保存连接设置", () -> {
            String modelUrl, mcpUrl;
            try { modelUrl = ServiceAddress.parse(model.getText().toString()); }
            catch (IllegalArgumentException e) { model.setError(e.getMessage()); return; }
            try { mcpUrl = ServiceAddress.parse(mcp.getText().toString()); }
            catch (IllegalArgumentException e) { mcp.setError(e.getMessage()); return; }
            prefs.edit().putString("model.url", modelUrl).putString("model.name", modelId.getText().toString().trim())
                    .putString("mcp.url", mcpUrl).apply();
            feedback.setText("已保存。可在演示会话中按次调用模型。");
        }, true), 10);
        add(feedback, 4);
        add(label("本机与权限", 19, INK, true), 12);
        add(label("草稿仅保存在本机。离线语音在使用时申请麦克风。", 14, MUTED, false), 4);
        noticeState = label("", 14, MUTED, false);
        add(noticeState, 6);
        updateNoticeStatus();
        add(button("下课提醒权限", () -> {
            if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
                    && !prefs.getBoolean("notice_permission_requested", false)) {
                prefs.edit().putBoolean("notice_permission_requested", true).apply();
                requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, NOTICE_PERMISSION);
            } else {
                startActivity(new Intent(android.provider.Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                        .putExtra(android.provider.Settings.EXTRA_APP_PACKAGE, getPackageName()));
            }
        }, false), 8);
        add(button("管理系统权限", () -> {
            Intent intent = new Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS);
            intent.setData(android.net.Uri.parse("package:" + getPackageName()));
            startActivity(intent);
        }, false), 8);
        add(button("恢复演示会话", () -> {
            SharedPreferences.Editor update = prefs.edit();
            for (ReplyInbox.Message sample : ReplyInbox.samples()) update.remove("demo.answered." + sample.peer);
            update.apply();
            switchToDemo();
        }, false), 8);
    }

    private void updateNoticeStatus() {
        if (noticeState != null) {
            boolean enabled = getSystemService(NotificationManager.class).areNotificationsEnabled();
            noticeState.setText("下课提醒 · 本应用通知" + (enabled ? "已允许" : "未开启"));
        }
    }

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        updateNoticeStatus();
    }

    @Override protected void onPause() {
        resumed = false;
        super.onPause();
    }

    private void wechatSettings() {
        boolean authorized = wechat.isAuthorized();
        add(label("微信只读连接", 19, INK, true), 12);
        add(label(authorized ? "本机已保存微信授权，仅按需读取私聊。" : "尚未授权。通过系统浏览器登录并确认只读范围。", 14, MUTED, false), 4);
        if (authorized) {
            add(button("查看微信待回复", () -> loadWechat(""), false), 8);
            Button revoke = button("撤销本机微信连接", () ->
                    new AlertDialog.Builder(this).setTitle("撤销这个微信连接？")
                            .setMessage("保留本机已有的回复草稿。")
                            .setNegativeButton("取消", null).setPositiveButton("撤销", (dialog, which) -> {
                                if (revoking) return;
                                revoking = true;
                                ++wechatEpoch;
                                wechat.revoke(result -> {
                                    revoking = false;
                                    if (isFinishing() || isDestroyed()) return;
                                    if (result.error != null && !result.error.isEmpty()) {
                                        new AlertDialog.Builder(this).setMessage(result.error).setPositiveButton("知道了", null).show();
                                    } else {
                                        getSystemService(NotificationManager.class).cancel(ReplySummaryNotice.TAG, ReplySummaryNotice.ID);
                                        switchToDemo();
                                    }
                                });
                            }).show(), false);
            add(revoke, 8);
        } else {
            Button authorize = button("授权只读微信", () -> {
                if (authorizing) return;
                authorizing = true;
                wechat.authorize(this, result -> {
                    authorizing = false;
                    if (isFinishing() || isDestroyed()) return;
                    if (result.error == null || result.error.isEmpty()) {
                        if ("settings".equals(page)) loadWechat("");
                        else if ("inbox".equals(page)) showInbox();
                    }
                    else new AlertDialog.Builder(this).setTitle("微信尚未连接").setMessage(result.error).setPositiveButton("知道了", null).show();
                });
            }, true);
            add(authorize, 8);
        }
    }

    private void voiceWechatSettings() {
        boolean authorized = voiceWechat.isAuthorized();
        add(label("语音微信", 19, INK, true), 16);
        add(label(authorized ? "本机连接仅用于读取。已有授权保持兼容，学习稳定版已硬关闭微信发送。"
                : "单独授权读取联系人和会话；学习稳定版不申请新的发送授权。", 14, MUTED, false), 4);
        Button action = button(authorized ? "撤销语音微信连接" : "授权语音读取微信", () -> {
            if (voiceAuthorizing || voiceRevoking) return;
            if (voiceWechat.isAuthorized()) {
                voiceRevoking = true;
                voiceWechat.revoke(result -> {
                    voiceRevoking = false;
                    if (isFinishing() || isDestroyed()) return;
                    if ("settings".equals(page)) showSettings();
                    if (result.error != null && !result.error.isEmpty()) {
                        new AlertDialog.Builder(this).setMessage(result.error).setPositiveButton("知道了", null).show();
                    }
                });
            } else {
                voiceAuthorizing = true;
                voiceWechat.authorize(this, result -> {
                    voiceAuthorizing = false;
                    if (isFinishing() || isDestroyed()) return;
                    if ("settings".equals(page)) showSettings();
                    if (result.error != null && !result.error.isEmpty()) {
                        new AlertDialog.Builder(this).setTitle("语音读取尚未连接")
                                .setMessage(result.error).setPositiveButton("知道了", null).show();
                    }
                });
            }
        }, !authorized);
        action.setEnabled(!voiceAuthorizing && !voiceRevoking);
        add(action, 8);
    }

    private EditText setting(String hint, String key, boolean url) {
        EditText input = new EditText(this);
        input.setSingleLine(true);
        input.setTextSize(15);
        input.setHint(hint);
        input.setContentDescription(hint);
        input.setInputType(InputType.TYPE_CLASS_TEXT | (url ? InputType.TYPE_TEXT_VARIATION_URI : 0));
        input.setFilters(new InputFilter[]{new InputFilter.LengthFilter(url ? 500 : 80)});
        input.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        input.setText(prefs.getString(key, ""));
        add(input, 3);
        return input;
    }
}
