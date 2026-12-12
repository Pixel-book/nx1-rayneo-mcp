package io.seagull.nx1.display;

import java.text.Normalizer;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.json.JSONObject;

/** Local, read-only intent routing. Never forward an unparsed utterance to contact search. */
final class WechatQuery {
    enum Kind { STATUS, CONTACT, RECENT, PENDING, UNCLEAR }
    final Kind kind;
    final String name;
    private WechatQuery(Kind kind,String name) { this.kind=kind; this.name=name; }
    private static final Pattern FIND=Pattern.compile(
        "^(?:(?:请|麻烦|帮我|帮忙|能不能|可以|给我|我要|我想|在|去|用|微信里?面?|通讯录里?|的|再|一下))*"
        +"(?:找找看|找一找|找找|找|搜索|搜一搜|搜搜|搜|查询|查找|查查|查一下|查)"
        +"(?:一下|下|个|一位|一个|叫做|叫|微信里?面?|的|通讯录里?|联系人|好友|朋友|尾号是?|备注是?)*+"
        +"([\\p{L}\\p{Nd}_.-]{1,40}?)(?:这(?:个|位)(?:微信)?(?:好友|联系人|朋友)|这个人|的微信|好吗|行吗|吧)?$");
    private static final Pattern RECIPIENT=Pattern.compile(
        "^(?:请|麻烦|帮我|给我|用微信|我想|我要|能不能)*(?:给|跟|向)([\\p{L}\\p{Nd}_.-]{1,40}?)"
        +"(?:发(?:一条|个|条)?微信|发(?:一条|个|条)?消息|回(?:一条|个|条)?微信|说一声)(?:.*)$");
    static WechatQuery parse(String text) {
        WechatQuery unknown=new WechatQuery(Kind.UNCLEAR,"");
        if(text==null || text.length()>256 || text.indexOf('\n')>=0 || text.indexOf('\r')>=0)return unknown;
        String q=Normalizer.normalize(text,Normalizer.Form.NFKC).toLowerCase(Locale.ROOT)
                .replaceAll("[\\s\\p{Z}，,。?？!！:：、]+","").replaceFirst("^(?:heyrayneo|小雷小雷)","");
        if(q.isEmpty() || q.matches(".*(?:别查|别找|别发|不要|不用|取消|停止|算了|撤销|别看|不许|顺便|然后|并且|再帮我|课表|未读|日历|天气|不想|没回我|未回我|回复我).*"))return unknown;
        Matcher recipient=RECIPIENT.matcher(q);
        if(recipient.matches())return new WechatQuery(Kind.CONTACT,recipient.group(1));
        if(q.matches(".*(?:发给|回复给|回给|转发|发送|发条|发个|发微信|发消息|发一条|帮我回|帮我给|替我回).*"))return unknown;
        boolean pending=q.matches(".*(?:待回|等(?:着)?我回|需要我回|该回谁|要回谁|忘(?:了|记)回|未回|没(?:有|来得及|顾上)?回|欠.*回复|等(?:着)?回复|得回谁).*");
        boolean status=q.contains("微信") && q.matches(".*(?:连上|连着|连接|连没连|连好|断开|掉线|在线|在不在|登录|登陆|授权|能用|能不能用|正常吗|通了没|通没通|能发吗|有权限).*");
        if(pending && status)return unknown;
        if(status)return new WechatQuery(Kind.STATUS,"");
        if(pending && !q.contains("没有回我"))
            return new WechatQuery(Kind.PENDING,"");
        if(q.matches(".*(?:最近|刚才|最新|刚刚|近几条|新消息|有哪些|有谁|谁给我|谁找我|谁联系我).*")
                && q.matches(".*(?:消息|微信|私聊|谁找我|谁联系我|聊天记录).*") && !q.matches(".*(?:联系人|好友|未读|没回我|回复我).*"))
            return new WechatQuery(Kind.RECENT,"");
        Matcher find=FIND.matcher(q);
        if(find.matches() && !find.group(1).matches("(?:消息|最近|微信|联系人|待办|课表|未读|好友|聊天记录|微信消息|未读消息|连接|通讯录|一下|看|谁)"))
            return new WechatQuery(Kind.CONTACT,find.group(1));
        return unknown;
    }
    JSONObject read(WechatWire.Read api) throws Exception {
        switch(kind) {
            case CONTACT: return new WechatReadAdapter(api).contacts(name);
            case RECENT: case PENDING: return new WechatReadAdapter(api).recent(kind==Kind.PENDING);
            case STATUS:
                JSONObject s=api.tool("wechat_get_connection_status",new JSONObject());
                boolean ok="online".equals(s.opt("state")) && Boolean.TRUE.equals(s.opt("authenticated"))
                        && Boolean.TRUE.equals(s.opt("identityVerified"));
                return new JSONObject().put("display_text",ok?"语音微信授权可用，账号在线。发消息还要看对应会话的权限。"
                        :"已连到微信服务，暂时无法确认小号在线或身份有效。");
            default: throw new IllegalArgumentException("query_unclear");
        }
    }
}
