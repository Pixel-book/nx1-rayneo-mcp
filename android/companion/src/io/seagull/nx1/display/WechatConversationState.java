package io.seagull.nx1.display;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;

/** On-demand, account-bound draft session. No network, model, Android or polling dependencies. */
final class WechatConversationState {
    interface Clock { long now(); }
    enum Stage { EMPTY, CANDIDATES, RECIPIENT_PENDING, SELECTED, SUGGESTIONS, DICTATING, DRAFT,
        SUBMITTED, SENT, NOT_SENT, UNCONFIRMED, CANCELLED, EXPIRED }
    static final long DEFAULT_TTL_MS = 5 * 60 * 1000L;
    static final int MAX_TEXT = 4096;

    static final class SuggestionContext {
        final String account, chatId, recipient, message, draft;
        final long revision;
        private final WechatConversationState owner;
        private SuggestionContext(WechatConversationState owner) {
            this.owner = owner;
            account = owner.account; chatId = owner.selected.peer;
            recipient = owner.selected.label; message = owner.selected.text;
            draft = owner.draft; revision = owner.revision;
        }
    }

    /** Freeze and persist this exact binding through WechatVoiceStore before any network send. */
    static final class Submission {
        final String account, chatId, recipient, text, requestId;
        final long createdAtMillis;
        private Submission(String account, ReplyInbox.Message selected, String text, long now) {
            this.account = account; chatId = selected.peer; recipient = selected.label;
            this.text = text; createdAtMillis = now;
            requestId = key(account, chatId, text);
        }
    }

    static final class View {
        final Stage stage;
        final String account, draft, recipientQuery;
        final long revision;
        final int pageStart,pageEnd;
        final List<ReplyInbox.Message> candidates;
        final ReplyInbox.Message selected;
        final List<String> suggestions;
        final Submission submission;
        private View(WechatConversationState source) {
            stage = source.stage; account = source.account; draft = source.draft;
            recipientQuery = source.recipientQuery; revision = source.revision;
            candidates = immutable(source.candidates); selected = source.selected;
            pageStart=source.pageStart;pageEnd=source.pageEnd;
            suggestions = immutable(source.suggestions); submission = source.submission;
        }
    }

    private final Clock clock;
    private final long ttlMillis;
    private String account = "", draft = "", recipientQuery = "";
    private List<ReplyInbox.Message> candidates = Collections.emptyList();
    private List<String> suggestions = Collections.emptyList();
    private ReplyInbox.Message selected;
    private Submission submission;
    private Stage stage = Stage.EMPTY;
    private long revision, lastAction;
    private int pageStart,pageEnd;
    private boolean active;

    WechatConversationState() { this(System::currentTimeMillis, DEFAULT_TTL_MS); }
    WechatConversationState(Clock clock, long ttlMillis) {
        if (clock == null || ttlMillis <= 0) throw new IllegalArgumentException("invalid_session_clock");
        this.clock = clock; this.ttlMillis = ttlMillis;
    }

    /** An explicit inbox query starts a fresh selection, including when the account stays the same. */
    synchronized View load(String account, List<ReplyInbox.Message> messages, boolean waitingOnly) {
        if (!identity(account) || messages == null) throw new IllegalArgumentException("invalid_inbox");
        List<ReplyInbox.Message> safe = new ArrayList<>();
        for (ReplyInbox.Message message : messages) {
            if (message != null && identity(message.peer) && message.label != null && message.text != null) safe.add(message);
        }
        List<ReplyInbox.Message> next = waitingOnly ? ReplyInbox.waiting(safe) : recent(safe);
        clear(Stage.CANDIDATES);
        this.account = account; candidates = next;
        pageStart=0;pageEnd=Math.min(3,candidates.size());
        touch();
        return new View(this);
    }

    /** Append only a verified page; old displayed numbers never change or select a different peer. */
    synchronized boolean appendPage(String account,long expectedRevision,List<ReplyInbox.Message> rows) {
        expire();
        if(!this.account.equals(account)||expectedRevision!=revision||selected!=null||!draft.isEmpty()
                ||submission!=null||!recipientQuery.isEmpty()||rows==null||rows.size()>3)return false;
        List<ReplyInbox.Message> combined=new ArrayList<>(candidates);Map<String,Boolean> seen=new HashMap<>();
        for(ReplyInbox.Message prior:combined)seen.put(prior.peer,true);
        for(ReplyInbox.Message row:recent(rows)) {
            if(row==null||!identity(row.peer)||row.label==null||row.text==null)return false;
            if(!seen.containsKey(row.peer)){combined.add(row);seen.put(row.peer,true);}
        }
        if(combined.size()>300)return false;
        if(combined.size()>candidates.size()){pageStart=candidates.size();pageEnd=combined.size();}
        candidates=combined;revision++;touch();return true;
    }

    /** Move only inside already displayed rows; caller verifies the current account before this commit. */
    synchronized boolean showPage(String account,long expectedRevision,int start,int end) {
        expire();
        if(!this.account.equals(account)||expectedRevision!=revision||selected!=null||!draft.isEmpty()
                ||submission!=null||!recipientQuery.isEmpty()||start<0||end<=start||end>candidates.size()||end-start>3)return false;
        pageStart=start;pageEnd=end;revision++;touch();return true;
    }

    /** Keep a standalone contact search available for follow-up, subject to the usual session expiry. */
    synchronized void loadContacts(String account,String query,List<ReplyInbox.Message> contacts) {
        if(!identity(query))throw new IllegalArgumentException("invalid_contact_query");
        load(account,contacts,false);
        recipientQuery=query;
    }

    synchronized boolean selectConversation(int number) {
        expire();
        if (number < 1 || number > candidates.size()) return false;
        selected = candidates.get(number - 1);
        if (recipientQuery.isEmpty()) draft = "";
        suggestions = Collections.emptyList(); submission = null;
        stage = draft.isEmpty() ? Stage.SELECTED : Stage.DRAFT; revision++; touch();
        return true;
    }

    synchronized boolean selectConversation(String chatId) {
        expire();
        for (int i = 0; i < candidates.size(); i++) {
            if (candidates.get(i).peer.equals(chatId)) return selectConversation(i + 1);
        }
        return false;
    }

    /** Preserve the complete dictated body while the owner corrects an unresolved recipient. */
    synchronized boolean pendingSend(String account, String query, String text) {
        if (!identity(account) || !identity(query) || !validText(text)) return false;
        clear(Stage.RECIPIENT_PENDING);
        this.account = account; recipientQuery = query; draft = text; touch();
        return true;
    }

    synchronized boolean pendingSend(String query, String text) {
        expire();
        return pendingSend(account, query, text);
    }

    synchronized boolean setContactCandidates(String account, List<ReplyInbox.Message> contacts) {
        return setContactCandidates(account, revision, contacts);
    }

    /** Pass the revision captured BEFORE contact lookup to reject a stale async lookup result. */
    synchronized boolean setContactCandidates(String account, long expectedRevision, List<ReplyInbox.Message> contacts) {
        expire();
        if (!this.account.equals(account) || recipientQuery.isEmpty() || selected != null
                || expectedRevision != revision || contacts == null) return false;
        List<ReplyInbox.Message> next = new ArrayList<>();
        Map<String, Boolean> seen = new HashMap<>();
        for (ReplyInbox.Message contact : contacts) {
            if (contact == null || !identity(contact.peer) || contact.label == null || contact.text == null
                    || seen.put(contact.peer, Boolean.TRUE) != null) return false;
            next.add(contact);
        }
        candidates = next;pageStart=0;pageEnd=Math.min(3,candidates.size()); revision++;
        return true;
    }

    /** Each request gets a fresh generation; only that generation may supply the two suggestions. */
    synchronized SuggestionContext suggestionContext() {
        expire();
        if (!editable()) return null;
        revision++; suggestions = Collections.emptyList();
        if (stage == Stage.SUGGESTIONS) stage = draft.isEmpty() ? Stage.SELECTED : Stage.DRAFT;
        touch();
        return new SuggestionContext(this);
    }

    synchronized boolean setSuggestions(SuggestionContext context, String first, String second) {
        expire();
        if (!editable() || context == null || context.owner != this || context.revision != revision
                || !account.equals(context.account) || !selected.peer.equals(context.chatId)
                || !validText(first) || !validText(second) || first.trim().equals(second.trim())) return false;
        List<String> next = new ArrayList<>(); next.add(first); next.add(second);
        suggestions = next; stage = Stage.SUGGESTIONS; revision++;
        // A background result does not extend the owner's idle session.
        return true;
    }

    /** 1/2 only copy a suggestion into the draft. 3 arms dictation; it never submits. */
    synchronized boolean choose(int number) {
        expire();
        if (!editable() || number < 1 || number > 3 || number < 3 && suggestions.size() != 2) return false;
        if (number == 3) stage = Stage.DICTATING;
        else { draft = suggestions.get(number - 1); stage = Stage.DRAFT; }
        revision++; touch(); return true;
    }

    synchronized boolean replaceDraft(String text) {
        expire();
        if (!editable() || !validText(text)) return false;
        draft = text; stage = Stage.DRAFT; revision++; touch(); return true;
    }

    /** Appends exactly what the owner supplied; no invented punctuation or message rewriting. */
    synchronized boolean appendDraft(String text) {
        expire();
        if (!editable() || !validText(text) || draft.length() + text.length() > MAX_TEXT) return false;
        draft += text; stage = Stage.DRAFT; revision++; touch(); return true;
    }

    synchronized void cancel() {
        expire();
        // A submitted message cannot be recalled locally or turned back into an editable draft.
        if (submission != null) return;
        selected = null; draft = ""; recipientQuery = ""; suggestions = Collections.emptyList();
        stage = Stage.CANCELLED; revision++;
        if (!account.isEmpty()) touch();
    }

    /** Caller invokes ONLY for the owner's explicit send command for the displayed recipient/draft. */
    synchronized Submission submitExplicit() {
        if (!WechatWritePolicy.SEND_ENABLED) return null;
        expire();
        if (!editable() || stage != Stage.DRAFT || !validText(draft)) return null;
        submission = new Submission(account, selected, draft, clock.now());
        stage = Stage.SUBMITTED; suggestions = Collections.emptyList(); revision++; touch();
        return submission;
    }

    /** null means uncertain. No receipt, even a definite failure, re-arms a submission. */
    synchronized boolean recordReceipt(String requestId, Boolean sent) {
        expire();
        if (submission == null || !submission.requestId.equals(requestId)) return false;
        if (stage == Stage.SENT || stage == Stage.NOT_SENT) return true;
        stage = sent == null ? Stage.UNCONFIRMED : sent ? Stage.SENT : Stage.NOT_SENT;
        return true;
    }

    synchronized View view() { expire(); return new View(this); }
    synchronized void reset() { clear(Stage.EMPTY); }

    private boolean editable() { return selected != null && submission == null; }
    private void touch() { lastAction = clock.now(); active = true; }
    private void expire() {
        if (!active) return;
        long now = clock.now();
        if (now < lastAction || now - lastAction >= ttlMillis) clear(Stage.EXPIRED);
    }
    private void clear(Stage next) {
        account = ""; draft = ""; recipientQuery = ""; selected = null; submission = null;
        candidates = Collections.emptyList(); suggestions = Collections.emptyList();
        pageStart=0;pageEnd=0;
        stage = next; active = false; revision++;
    }
    private static boolean identity(String value) {
        return value != null && !value.trim().isEmpty() && value.length() <= 512 && value.indexOf('\0') < 0;
    }
    private static boolean validText(String value) {
        if (value == null || value.trim().isEmpty() || value.length() > MAX_TEXT || value.indexOf('\0') >= 0) return false;
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (Character.isISOControl(c) && c != '\n' && c != '\r' && c != '\t') return false;
            if (Character.isHighSurrogate(c)) {
                if (++i >= value.length() || !Character.isLowSurrogate(value.charAt(i))) return false;
            } else if (Character.isLowSurrogate(c)) return false;
        }
        return true;
    }
    private static <T> List<T> immutable(List<T> source) {
        return Collections.unmodifiableList(new ArrayList<>(source));
    }
    private static List<ReplyInbox.Message> recent(List<ReplyInbox.Message> messages) {
        Map<String, ReplyInbox.Message> latest = new HashMap<>();
        for (ReplyInbox.Message item : messages) {
            ReplyInbox.Message prior = latest.get(item.peer);
            if (prior == null || item.time > prior.time || item.time == prior.time
                    && (item.sequence > prior.sequence || item.sequence == prior.sequence && item.mine && !prior.mine)) {
                latest.put(item.peer, item);
            }
        }
        List<ReplyInbox.Message> rows = new ArrayList<>(latest.values());
        Collections.sort(rows, (a, b) -> {
            int order = Long.compare(b.time, a.time);
            return order == 0 ? a.peer.compareTo(b.peer) : order;
        });
        return rows;
    }
    private static String key(String account, String chat, String text) {
        try {
            String binding = UUID.randomUUID() + "\0" + account + "\0" + chat + "\0" + text;
            byte[] bytes = MessageDigest.getInstance("SHA-256").digest(binding.getBytes(StandardCharsets.UTF_8));
            char[] hex = "0123456789abcdef".toCharArray();
            StringBuilder out = new StringBuilder("vx-");
            for (byte value : bytes) { out.append(hex[(value & 255) >>> 4]); out.append(hex[value & 15]); }
            return out.toString();
        } catch (NoSuchAlgorithmException impossible) { throw new IllegalStateException(impossible); }
    }
}
