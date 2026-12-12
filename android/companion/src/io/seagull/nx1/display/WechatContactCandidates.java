package io.seagull.nx1.display;

import android.icu.text.Transliterator;
import java.text.Normalizer;
import java.util.*;
import java.util.regex.*;
import org.json.*;

/** Suggestions only. Even an exact match needs explicit selection by the owner. */
final class WechatContactCandidates {
    interface Phonetic { String key(String text); }
    private static final Pattern DIGITS = Pattern.compile("^(.*?)([0-9]+)$");
    private static final Pattern SPOKEN = Pattern.compile("^(.*?)([0-9零〇一幺二两三四五六七八九十]+)$");
    private final Phonetic phonetic;
    WechatContactCandidates() { this(androidPhonetic()); }
    WechatContactCandidates(Phonetic phonetic) { this.phonetic=phonetic; }
    private static Phonetic androidPhonetic() {
        try {
            final Transliterator latin=Transliterator.getInstance("Han-Latin; Latin-ASCII; Lower");
            return value->{synchronized(latin){return normal(latin.transliterate(value));}};
        } catch(RuntimeException | LinkageError unavailable) {return WechatContactCandidates::normal;}
    }
    static String normal(String value) {
        return value==null?"":Normalizer.normalize(value,Normalizer.Form.NFKC).toLowerCase(Locale.ROOT)
                .replaceAll("[\\p{Z}\\p{P}\\p{S}\\s]+","");
    }
    static boolean helperAlias(String query) {
        return Arrays.asList("文件传输助手","微信文件传输助手","文件助手","文件传送助手","文件传输小助手","filehelper").contains(normal(query));
    }
    private String key(String value) {
        try{return normal(phonetic.key(value));}catch(RuntimeException unavailable){return normal(value);}
    }
    private static String[] suffix(String value,boolean spoken) {
        Matcher match=DIGITS.matcher(value);
        if(!spoken)return match.matches()?new String[]{match.group(1),match.group(2)}:null;
        match=SPOKEN.matcher(value);
        if(!match.matches())return null;
        String numeral=match.group(2).replace('幺','一'),digits="零一二三四五六七八九",result="";
        if(numeral.indexOf('十')>=0) {
            if(!numeral.matches("[一二两三四五六七八九]?十[一二三四五六七八九]?"))return null;
            int ten=numeral.indexOf('十'),high=ten==0?1:digits.indexOf(numeral.charAt(0)=='两'?'二':numeral.charAt(0));
            int low=ten==numeral.length()-1?0:digits.indexOf(numeral.charAt(ten+1));
            result=Integer.toString(high*10+low);
        } else {
            for(int i=0;i<numeral.length();i++) {
                char c=numeral.charAt(i);
                result+=c>='0'&&c<='9'?c-'0':digits.indexOf(c=='〇'?'零':c=='两'?'二':c);
            }
        }
        return new String[]{match.group(1),result};
    }
    static String numberHint(String query) {
        String[] numeric=suffix(normal(query),true);
        return numeric!=null && numeric[1].length()>=3?numeric[1]:"";
    }
    private static boolean near(String a,String b) {
        int limit=Math.max(a.length(),b.length())>=9?2:1;
        return a.length()>=4 && b.length()>=4 && distance(a,b,limit)<=limit;
    }
    private int score(String query,String name) {
        if(name.isEmpty())return 0;
        String q=normal(query),n=normal(name);
        if(q.equals(n))return 100;
        String[] ns=suffix(n,false),qs=suffix(q,true);
        if(ns!=null) {
            if(ns[0].equals(q) || qs==null && key(ns[0]).equals(key(q)))return 78;
            // Keep a numeral in the name (e.g. 张三) when the remaining characters are the spoken suffix.
            if(q.startsWith(ns[0]) && q.length()>ns[0].length()) {
                String[] tail=suffix(q.substring(ns[0].length()),true);
                if(tail!=null && tail[0].isEmpty())qs=new String[]{ns[0],tail[1]};
            }
            if(qs!=null) {
                if(!ns[1].replaceFirst("^0+(?!$)","").equals(qs[1].replaceFirst("^0+(?!$)","")))return 0;
                if(qs[0].isEmpty())return qs[1].length()>=3?76:0;
                String a=key(qs[0]),b=key(ns[0]);
                if(!a.isEmpty() && a.equals(b))return 96;
                if(near(a,b) || qs[0].length()>=3 && ns[0].length()>=3 && distance(qs[0],ns[0],1)<=1)return 84;
                if(qs[1].length()>=3 && qs[1].equals(ns[1]))return 55;
            } else {
                if(q.length()>=2 && ns[0].contains(q))return 72;
                if(near(key(q),key(ns[0])))return 68;
                if(q.length()>=2 && ns[0].length()>=2 && distance(q,ns[0],1)<=1)return 69;
            }
        }
        if(suffix(q,false)!=null || ns!=null)return 0;
        String qk=key(q),nk=key(n);
        if(!qk.isEmpty() && qk.equals(nk))return 90;
        if(qs!=null && key(qs[0]).equals(nk))return 0;
        if(q.length()>=2 && n.contains(q))return 72;
        if(q.length()>=2 && n.length()>=2 && distance(q,n,1)<=1)return 70;
        if(near(qk,nk))return 65;
        return 0;
    }
    private static int distance(String a,String b,int limit) {
        int[] ac=a.codePoints().toArray(),bc=b.codePoints().toArray();
        if(Math.abs(ac.length-bc.length)>limit)return limit+1;
        int[] row=new int[bc.length+1];for(int j=0;j<row.length;j++)row[j]=j;
        for(int i=1;i<=ac.length;i++) {
            int prior=row[0],best=i;row[0]=i;
            for(int j=1;j<=bc.length;j++) {
                int old=row[j];row[j]=Math.min(Math.min(row[j]+1,row[j-1]+1),prior+(ac[i-1]==bc[j-1]?0:1));
                prior=old;best=Math.min(best,row[j]);
            }
            if(best>limit)return limit+1;
        }
        return row[bc.length];
    }
    List<JSONObject> rank(String query,JSONArray contacts)throws Exception {
        if(query==null || normal(query).isEmpty() || query.length()>128)throw new IllegalArgumentException("candidate query");
        Map<String,JSONObject> best=new HashMap<>();
        for(int i=0;i<contacts.length();i++) {
            JSONObject item=contacts.getJSONObject(i);String id=WechatProjection.string(item,"id");
            if(!WechatReadAdapter.contactId(id) || item.has("roomId") && !item.isNull("roomId")
                    || "group".equals(WechatProjection.string(item,"kind")))continue;
            if(item.has("username") && !item.isNull("username") && !id.equals(WechatProjection.string(item,"username")))continue;
            String nickname=WechatProjection.string(item,"nickname"),remark=WechatProjection.string(item,"remark");
            String alias=WechatProjection.string(item,"alias"),display=WechatProjection.string(item,"displayName");
            if(nickname.length()>256 || remark.length()>256 || alias.length()>256 || display.length()>256)continue;
            Set<String> names=new LinkedHashSet<>(Arrays.asList(remark,nickname,display,alias));names.remove("");
            if("filehelper".equals(id)&&helperAlias(query))names.add("文件传输助手");
            int score="filehelper".equals(id)&&helperAlias(query)?100:0;
            for(String name:names)score=Math.max(score,score(query,name));if(score==0)continue;
            String reason=score==100?"exact":score==96?"spoken_number":score==90?"homophone":score==78?"number_suffix":score==55?"number_only":"similar";
            JSONObject prior=best.get(id);
            if(prior==null || score>prior.getInt("score"))best.put(id,WechatWire.obj("chatId",id,"label",names.iterator().next(),
                    "nickname",nickname,"remark",remark,"match",reason,"score",score));
        }
        List<JSONObject> ranked=new ArrayList<>(best.values());
        Collections.sort(ranked,(a,b)->{int cmp=Integer.compare(b.optInt("score"),a.optInt("score"));
            return cmp==0?a.optString("chatId").compareTo(b.optString("chatId")):cmp;});
        return labels(ranked);
    }
    /** The server's phonetic matches are suggestions, never recipient selection or send authorization. */
    List<JSONObject> verifiedServerRows(JSONArray contacts,String account)throws Exception {
        if(contacts.length()>3)throw new java.io.IOException("aggregate_invalid");
        List<JSONObject> ranked=new ArrayList<>();Set<String> seen=new HashSet<>();
        for(int i=0;i<contacts.length();i++) {
            JSONObject item=contacts.getJSONObject(i);String id=WechatProjection.string(item,"id");
            if(!WechatReadAdapter.contactId(id)||!seen.add(id)||!item.isNull("roomId")||"group".equals(item.optString("kind"))
                    ||!item.isNull("username")&&!id.equals(item.optString("username"))
                    ||!item.isNull("accountId")&&!account.equals(item.optString("accountId")))throw new java.io.IOException("aggregate_invalid");
            String reason=WechatProjection.string(item,"match");
            if(!Arrays.asList("exact","homophone","similar","spoken_number","number_suffix","number_only","helper_alias").contains(reason)
                    ||"helper_alias".equals(reason)&&!"filehelper".equals(id))throw new java.io.IOException("aggregate_invalid");
            List<String> names=new ArrayList<>();
            for(String field:Arrays.asList("remark","nickname","displayName","alias")) {
                Object raw=item.opt(field);
                if(raw!=null && raw!=JSONObject.NULL && !(raw instanceof String))throw new java.io.IOException("aggregate_invalid");
                String name=WechatProjection.string(item,field);
                if(name.length()>256||name.indexOf('\0')>=0)throw new java.io.IOException("aggregate_invalid");
                if(!name.isEmpty())names.add(name);
            }
            if(names.isEmpty()&&"filehelper".equals(id))names.add("文件传输助手");
            if(names.isEmpty())throw new java.io.IOException("aggregate_invalid");
            ranked.add(WechatWire.obj("chatId",id,"label",names.get(0),"nickname",WechatProjection.string(item,"nickname"),
                    "remark",WechatProjection.string(item,"remark"),"match",reason));
        }
        return labels(ranked);
    }
    private List<JSONObject> labels(List<JSONObject> ranked)throws Exception {
        Set<String> labels=new HashSet<>(),duplicates=new HashSet<>();
        for(JSONObject item:ranked) {
            String label=shortLabel(item.getString("label"),16);
            if(!labels.add(label))duplicates.add(label);
        }
        for(JSONObject item:ranked) {
            item.remove("score");String name=item.getString("label");
            if(!duplicates.contains(shortLabel(name,16)))continue;
            String nick=shortLabel(item.getString("nickname"),7),id=item.getString("chatId");
            String hint=shortLabel(name,7)+"·"+nick;
            if(nick.isEmpty() || nick.equals(shortLabel(name,7)) || !labels.add(hint))
                hint=shortLabel(name,8)+"·尾号"+id.substring(Math.max(0,id.length()-4));
            item.put("label",hint);
        }
        return ranked;
    }
    private static String shortLabel(String value,int max) {
        if(value.length()<=max)return value;
        int end=max-1;if(Character.isHighSurrogate(value.charAt(end-1)))end--;
        return value.substring(0,end)+"…";
    }
}
