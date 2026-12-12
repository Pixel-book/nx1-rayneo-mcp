package io.seagull.nx1.rayneobridge;

/** Validated source-bound interpretation only. This object is never permission to send a message. */
public final class TypedIntent {
    public final String action;
    public final String asrSha256;
    public final SourceSpan recipient;
    public final SourceSpan body;
    public final String reason;
    /** Canonical, validated conversation action; never a caller supplied endpoint or grant. */
    public final String conversationJson;

    TypedIntent(String action,String digest,SourceSpan recipient,SourceSpan body,String reason) {
        this(action,digest,recipient,body,reason,null);
    }
    TypedIntent(String action,String digest,SourceSpan recipient,SourceSpan body,String reason,String conversationJson) {
        this.action=action;this.asrSha256=digest;this.recipient=recipient;this.body=body;this.reason=reason;
        this.conversationJson=conversationJson;
    }

    public boolean isSendAuthorized() { return false; }

    /** Deliberately omits private ASR, recipient, body and fingerprint from diagnostic stringification. */
    @Override public String toString() { return "TypedIntent(action="+action+",authority=parsed_intent_only)"; }

    public static final class SourceSpan {
        public final int startCp;
        public final int endCp;
        public final String text;
        SourceSpan(int start,int end,String text){this.startCp=start;this.endCp=end;this.text=text;}
        @Override public String toString(){return "SourceSpan(startCp="+startCp+",endCp="+endCp+")";}
    }
}
