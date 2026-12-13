// Synthetic contact IDs, names, numbers and message bodies only.
package io.seagull.nx1.display;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.atomic.AtomicInteger;

public final class WechatConversationStateTest {
    private static int checks;
    private static final class Clock implements WechatConversationState.Clock {
        long now = 1000;
        public long now() { return now; }
    }
    private static WechatConversationState prepared(Clock clock) {
        WechatConversationState state = new WechatConversationState(clock, 100);
        state.load("account-a", ReplyInbox.samples(), true);
        check(state.selectConversation(1), "select first waiting conversation");
        return state;
    }
    private static void check(boolean condition, String reason) {
        checks++;
        if (!condition) throw new AssertionError(reason);
    }
    private static void same(Object expected, Object actual, String reason) {
        check(expected == null ? actual == null : expected.equals(actual), reason + ": " + actual);
    }
    private static void pass(String name) { System.out.println("PASS " + name); }

    private static void inboxDirection() {
        WechatConversationState state = new WechatConversationState(new Clock(), 100);
        WechatConversationState.View waiting = state.load("account-a", ReplyInbox.samples(), true);
        same(2, waiting.candidates.size(), "read and unread inbound messages both wait");
        same("demo-lin", waiting.candidates.get(1).peer, "read inbound remains waiting");
        same("demo-zhou", waiting.candidates.get(0).peer, "newest conversation first");
        same(3, state.load("account-a", ReplyInbox.samples(), false).candidates.size(), "recent includes owner-last chat");
        List<ReplyInbox.Message> tie = Arrays.asList(
                new ReplyInbox.Message("same", "同名", "收到", 1, 2, true, true),
                new ReplyInbox.Message("same", "同名", "问题", 1, 2, false, true));
        same(0, state.load("account-a", tie, true).candidates.size(), "owner wins exact time/sequence tie");
        check(state.load("account-a", tie, false).candidates.get(0).mine, "recent uses same tie rule");
        pass("inbox direction and read-state independence");
    }

    private static void suggestionAndDraftFlow() {
        WechatConversationState state = prepared(new Clock());
        WechatConversationState.SuggestionContext context = state.suggestionContext();
        same("account-a", context.account, "model context account");
        same("demo-zhou", context.chatId, "model context exact recipient");
        check(!state.setSuggestions(context, "同一建议", "同一建议"), "two suggestions must differ");
        check(state.setSuggestions(context, "明天下午两点见。", "我晚点告诉你时间。"), "two model suggestions accepted");
        check(state.choose(2), "choose second");
        same("我晚点告诉你时间。", state.view().draft, "choice saved as draft");
        same(null, state.view().submission, "number does not send");
        check(state.choose(1), "can revise by choosing first");
        check(state.choose(3), "three arms dictation");
        same(WechatConversationState.Stage.DICTATING, state.view().stage, "dictation stage");
        same(null, state.submitExplicit(), "dictation must finish before send");
        check(state.replaceDraft("改到三点吧。"), "dictate replacement");
        check(state.appendDraft(" 我在门口等你。"), "append same draft");
        same("改到三点吧。 我在门口等你。", state.view().draft, "append preserves text");
        same(context.chatId, state.view().selected.peer, "editing keeps recipient");
        long revision = state.view().revision;
        same(null, state.submitExplicit(), "study build rejects even explicit submission");
        same(null, state.submitExplicit(), "repeat submission also rejected");
        same(revision, state.view().revision, "rejection preserves local state revision");
        same("改到三点吧。 我在门口等你。", state.view().draft, "rejection keeps draft body");
        same("demo-zhou", state.view().selected.peer, "rejection keeps recipient");
        check(state.replaceDraft("changed") && state.appendDraft("changed"), "local draft stays editable");
        state.cancel();
        same(WechatConversationState.Stage.CANCELLED, state.view().stage, "local draft cancellation works");
        pass("suggestions -> choose -> dictate -> replace -> append -> submission disabled");
    }

    private static void isolationAndStaleModels() {
        Clock clock = new Clock();
        WechatConversationState state = prepared(clock);
        WechatConversationState.SuggestionContext old = state.suggestionContext();
        WechatConversationState.SuggestionContext current = state.suggestionContext();
        check(!state.setSuggestions(old, "old one", "old two"), "older model request rejected");
        check(state.setSuggestions(current, "one", "two"), "latest request accepted");
        check(!state.setSuggestions(current, "duplicate one", "duplicate two"), "duplicate callback rejected");
        old = state.suggestionContext();
        check(state.replaceDraft("本人新口述"), "owner can edit during request");
        check(!state.setSuggestions(old, "overwrite", "overwrite2"), "model cannot overwrite later owner edit");
        old = state.suggestionContext();
        check(state.selectConversation("demo-lin"), "switch peer by stable ID");
        check(!state.setSuggestions(old, "wrong peer", "wrong peer2"), "old peer callback rejected");
        check(state.replaceDraft("private draft"), "draft in old account");
        old = state.suggestionContext();
        state.load("account-b", ReplyInbox.samples(), true);
        same("", state.view().draft, "account switch clears plaintext draft");
        same(null, state.view().selected, "account switch clears selected peer");
        check(state.selectConversation(1), "same peer under second account");
        check(!state.setSuggestions(old, "wrong account", "wrong account2"), "old account callback rejected");
        WechatConversationState other = prepared(clock);
        check(!state.setSuggestions(other.suggestionContext(), "foreign", "foreign2"), "foreign session callback rejected");
        pass("account, recipient and model-generation isolation");
    }

    private static void recipientCorrection() {
        Clock clock = new Clock();
        WechatConversationState state = new WechatConversationState(clock, 100);
        check(!state.pendingSend("错误人名", "完整的正文。"), "unknown account cannot hold actionable draft");
        check(state.pendingSend("account-a", "林同穴", "完整的正文。\n标点也保留。"), "unresolved name and body stored");
        long rev = state.view().revision;
        List<ReplyInbox.Message> contacts = Arrays.asList(
                new ReplyInbox.Message("contact-a", "林同学", "", 0, 0, false, true),
                new ReplyInbox.Message("contact-b", "林同学", "", 0, 0, false, true));
        check(!state.setContactCandidates("account-b", rev, contacts), "wrong account candidates rejected");
        check(state.setContactCandidates("account-a", rev, contacts), "similar name candidates loaded");
        same("林同穴", state.view().recipientQuery, "original ASR query retained");
        same(null, state.submitExplicit(), "unselected recipient cannot send");
        check(state.selectConversation(2), "owner selects same-name candidate by number");
        same("contact-b", state.view().selected.peer, "selection binds exact candidate ID");
        same("完整的正文。\n标点也保留。", state.view().draft, "recipient correction keeps original body");
        same(WechatConversationState.Stage.DRAFT, state.view().stage, "selection only produces draft");
        same(null, state.view().submission, "recipient choice never sends");
        same(null, state.submitExplicit(), "corrected recipient still cannot submit in study build");
        check(state.pendingSend("account-a", "new name", "新正文"), "new recipient request starts new draft");
        check(!state.setContactCandidates("account-a", rev, contacts), "stale search cannot populate new draft");
        same(0, state.view().candidates.size(), "stale candidates not leaked");
        pass("ASR recipient correction retains body with sending disabled");
    }

    private static void receiptsNeverResubmit() {
        for (Boolean receipt : new Boolean[]{Boolean.TRUE, Boolean.FALSE, null}) {
            WechatConversationState state = prepared(new Clock());
            state.replaceDraft("测试内容");
            same(null, state.submitExplicit(), "no submission can be created");
            check(!state.recordReceipt("vx-unsubmitted-fixture", receipt), "unsolicited receipt rejected");
            same(WechatConversationState.Stage.DRAFT, state.view().stage, "receipt cannot manufacture sent state");
            same("测试内容", state.view().draft, "receipt preserves local draft");
            same(null, state.submitExplicit(), "receipt cannot re-enable send");
        }
        pass("all unsubmitted receipts rejected in read-only study build");
    }

    private static void expiryAndCancellation() {
        Clock clock = new Clock();
        WechatConversationState state = prepared(clock);
        state.replaceDraft("private");
        WechatConversationState.SuggestionContext model = state.suggestionContext();
        clock.now += 99;
        check(state.setSuggestions(model, "late one", "late two"), "result before expiry");
        same(WechatConversationState.Stage.SUGGESTIONS, state.view().stage, "reading before deadline");
        clock.now++;
        same(WechatConversationState.Stage.EXPIRED, state.view().stage, "reads and callbacks do not extend TTL");
        same("", state.view().account, "expired account cleared");
        same("", state.view().draft, "expired draft cleared");
        same(0, state.view().candidates.size(), "expired message samples cleared");
        same(null, state.submitExplicit(), "expired session cannot submit");
        check(!state.setSuggestions(model, "too late", "too late2"), "expired model result rejected");
        state.load("account-a", ReplyInbox.samples(), true);
        state.selectConversation(1); state.replaceDraft("private"); state.cancel();
        same(WechatConversationState.Stage.CANCELLED, state.view().stage, "cancelled");
        same("", state.view().draft, "cancel clears draft");
        same(null, state.submitExplicit(), "cancel cannot send");
        check(state.selectConversation(2), "cancel allows new selection");
        state.replaceDraft("private"); clock.now--;
        same(WechatConversationState.Stage.EXPIRED, state.view().stage, "backwards clock expires session");
        pass("idle cleanup, cancellation and clock rollback");
    }

    private static void validationAndSnapshots() {
        Clock clock = new Clock();
        WechatConversationState state = prepared(clock);
        check(!state.choose(0) && !state.choose(4) && !state.choose(1), "invalid/unavailable choices do nothing");
        check(!state.selectConversation(0) && !state.selectConversation(3), "invalid recipient numbers do nothing");
        check(!state.replaceDraft(" ") && !state.replaceDraft("bad\0body") && !state.replaceDraft("bad\ud800"), "bad content blocked");
        check(!state.replaceDraft("bad\u0001body"), "non-text control characters rejected");
        check(state.replaceDraft("收到😊\n明天见。"), "unicode and line breaks retained");
        WechatConversationState.View frozen = state.view();
        state.appendDraft(" 好。");
        same("收到😊\n明天见。", frozen.draft, "view does not change with later edits");
        boolean immutable = false;
        try { frozen.candidates.clear(); } catch (UnsupportedOperationException expected) { immutable = true; }
        check(immutable, "candidate view immutable");
        char[] large = new char[WechatConversationState.MAX_TEXT]; Arrays.fill(large, 'x');
        check(state.replaceDraft(new String(large)), "maximum draft accepted");
        check(!state.appendDraft("x"), "append enforces maximum");
        clock.now += 100;
        check(!state.replaceDraft("late"), "expired inputs cannot restore context");
        pass("input bounds and immutable UI snapshots");
    }

    private static void concurrentSubmit() throws Exception {
        WechatConversationState state = prepared(new Clock());
        state.replaceDraft("一次就好");
        CountDownLatch start = new CountDownLatch(1);
        AtomicInteger snapshots = new AtomicInteger();
        List<Thread> threads = new ArrayList<>();
        for (int i = 0; i < 12; i++) {
            Thread thread = new Thread(() -> {
                try { start.await(); if (state.submitExplicit() != null) snapshots.incrementAndGet(); }
                catch (InterruptedException error) { throw new AssertionError(error); }
            });
            threads.add(thread); thread.start();
        }
        start.countDown();
        for (Thread thread : threads) thread.join();
        same(0, snapshots.get(), "all concurrent submissions remain disabled");
        pass("concurrent explicit submissions are all disabled");
    }

    public static void main(String[] args) throws Exception {
        inboxDirection(); suggestionAndDraftFlow(); isolationAndStaleModels(); recipientCorrection();
        receiptsNeverResubmit(); expiryAndCancellation(); validationAndSnapshots(); concurrentSubmit();
        System.out.println("PASS " + checks + " assertions; synthetic data only; network calls=0");
    }
}
