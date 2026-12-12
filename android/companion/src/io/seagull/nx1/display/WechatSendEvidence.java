package io.seagull.nx1.display;

import io.seagull.nx1.rayneobridge.TypedIntent;
import io.seagull.nx1.rayneobridge.VoiceIntent;
import java.util.Arrays;
import java.util.regex.Pattern;

/** Conservative evidence in this owner's ASR, independent of the model's chosen action. */
final class WechatSendEvidence {
    private static final char RECIPIENT='\ufff0', BODY='\ufff1';
    private static final String POLITE="(?:(?:请(?:你)?|麻烦(?:你)?)(?:帮我|替我|给我)?|帮我|替我|给我)?";
    private static final String NOW="(?:(?:现在|马上|立即|直接))?";
    private static final String END="[。.!！]*";
    private static final String B="(?:"+BODY+"|“"+BODY+"”|\""+BODY+"\"|「"+BODY+"」|『"+BODY+"』)";
    private static final String VIA="(?:(?:在|用|通过)微信(?:上)?)?";
    private static final String TEXT="(?:说|内容(?:是|为)|[:：])?"+B;
    private static final String MESSAGE="(?:发(?:一条)?(?:微信|消息|信息)|发送(?:一条)?(?:微信|消息|信息))";
    private static final Pattern[] FULL={
        Pattern.compile(POLITE+NOW+VIA+"(?:给|向)"+RECIPIENT+MESSAGE+TEXT+END),
        Pattern.compile(POLITE+NOW+VIA+MESSAGE+"给"+RECIPIENT+TEXT+END),
        Pattern.compile(POLITE+NOW+VIA+"(?:回复|回(?:复)?给)"+RECIPIENT+TEXT+END),
        Pattern.compile(POLITE+NOW+VIA+"给"+RECIPIENT+"(?:回复|回)(?:微信|消息|信息)?"+TEXT+END),
        Pattern.compile("(?:请(?:你)?|麻烦(?:你)?|帮我|替我|给我)"+NOW+VIA+"告诉"+RECIPIENT+TEXT+END),
        Pattern.compile(NOW+"(?:在|用|通过)微信(?:上)?告诉"+RECIPIENT+TEXT+END),
        Pattern.compile(POLITE+NOW+"(?:把|将)"+B+"(?:用微信)?(?:发给|发送给)"+RECIPIENT+END)
    };
    private static final String FILLER="(?:(?:好的?|嗯|行)[,，]?)?";
    private static final String DRAFT_OBJECT="(?:这(?:一)?条(?:消息|回复)?|当前草稿|这份草稿|这个回复|这段话|它)";
    private static final String SEND="(?:发送|发出去|发出|发)";
    private static final Pattern DRAFT=Pattern.compile(FILLER+POLITE+NOW+"(?:"
            +"(?:确认|就这样|就|就按这(?:条|版)|按这(?:条|版))?"+SEND
            +"|(?:把|将)?"+DRAFT_OBJECT+SEND
            +"|"+SEND+DRAFT_OBJECT
            +"|(?:把"+DRAFT_OBJECT+")?(?:发给|发送给)(?:他|她|对方)"
            +"|可以发了)(?:吧|就行|即可)?"+END);
    private static final Pattern CANCEL_TAIL=Pattern.compile("[，,。；;](?:算了[，,]?)?(?:不要发|别发|先别发|先不要发|取消(?:发送)?|算了|不用发了|暂时不发)(?:了|吧)?[。.!！]*$");
    private static final Pattern QUESTION_TAIL=Pattern.compile("[，,](?:这样)?(?:可以(?:发送)?|能发|能发送|行|好)(?:吗|么)[?？。]*$");

    private WechatSendEvidence() {}

    static boolean draft(String raw) {
        if(raw==null || raw.length()>256)return false;
        String value=surface(raw);
        return value!=null && DRAFT.matcher(value).matches();
    }

    static boolean full(String raw,TypedIntent intent) {
        if(intent==null || !VoiceIntent.WECHAT_SEND.equals(intent.action) || intent.recipient==null || intent.body==null)return false;
        try {
            if(!VoiceIntent.validateAsr(raw).equals(intent.asrSha256))return false;
            TypedIntent.SourceSpan recipient=intent.recipient,body=intent.body;
            if(Arrays.asList("我","你","他","她","他们","她们","对方","自己","某人","这个人").contains(recipient.text))return false;
            int rs=raw.offsetByCodePoints(0,recipient.startCp),re=raw.offsetByCodePoints(0,recipient.endCp);
            int bs=raw.offsetByCodePoints(0,body.startCp),be=raw.offsetByCodePoints(0,body.endCp);
            if(!raw.substring(rs,re).equals(recipient.text)||!raw.substring(bs,be).equals(body.text))return false;
            return fullSurface(raw,rs,re,bs,be);
        }catch(Exception invalid){return false;}
    }

    static boolean legacy(String raw,WechatVoice.Command command) {
        if(command==null || raw==null)return false;
        WechatVoice.Command reparsed=WechatVoice.parse(raw);
        if(reparsed==null || !command.recipient.equals(reparsed.recipient) || !command.text.equals(reparsed.text))return false;
        int bs=raw.length()-command.text.length();
        String prefix=raw.substring(0,bs);
        int marker=prefix.lastIndexOf("发微信说");
        if(marker<0 || marker+4!=bs)return false;
        int re=marker;while(re>0 && Character.isWhitespace(raw.charAt(re-1)))re--;
        int rs=re-command.recipient.length();
        if(rs<0 || !raw.substring(rs,re).equals(command.recipient))return false;
        return fullSurface(raw,rs,re,bs,raw.length());
    }

    private static boolean fullSurface(String raw,int rs,int re,int bs,int be) {
        if(raw.indexOf(RECIPIENT)>=0 || raw.indexOf(BODY)>=0 || Math.max(rs,bs)<Math.min(re,be))return false;
        // A later spoken cancellation is not swallowed into an unquoted body by a mistaken model span.
        boolean quoted=bs>0 && be<raw.length() && ((raw.charAt(bs-1)=='“'&&raw.charAt(be)=='”')
                || (raw.charAt(bs-1)=='"'&&raw.charAt(be)=='"') || (raw.charAt(bs-1)=='「'&&raw.charAt(be)=='」')
                || (raw.charAt(bs-1)=='『'&&raw.charAt(be)=='』'));
        String bodySurface=raw.substring(bs,be).replaceAll("[\\s\\p{Z}]+","");
        if(!quoted && (CANCEL_TAIL.matcher(bodySurface).find()||QUESTION_TAIL.matcher(bodySurface).find()))return false;
        String masked=rs<bs?raw.substring(0,rs)+RECIPIENT+raw.substring(re,bs)+BODY+raw.substring(be)
                :raw.substring(0,bs)+BODY+raw.substring(be,rs)+RECIPIENT+raw.substring(re);
        String value=surface(masked);
        if(value==null)return false;
        for(Pattern pattern:FULL)if(pattern.matcher(value).matches())return true;
        return false;
    }

    private static String surface(String raw) {
        if(raw==null || raw.indexOf('\0')>=0)return null;
        String value=raw.trim();int at=0;
        // Some ASR fixtures begin with an emoji. Quotes, words and question marks are never discarded.
        while(at<value.length()) {
            int cp=value.codePointAt(at);
            if(Character.getType(cp)!=Character.OTHER_SYMBOL)break;
            at+=Character.charCount(cp);
        }
        value=value.substring(at).replaceAll("[\\s\\p{Z}]+","");
        value=value.replaceFirst("^(?i:heyrayneo)[,，、:：]*","");
        value=value.replaceFirst("^(?:小雷|雷鸟)[,，:：]+","");
        return value;
    }
}
