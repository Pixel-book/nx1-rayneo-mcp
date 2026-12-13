package io.seagull.nx1.display;

public final class LinkDecisionTest {
    static int checks;
    static void check(String got,String expected) {
        checks++;
        if(!got.equals(expected))throw new AssertionError(checks+" "+got+" != "+expected);
    }
    public static void main(String[] args) {
        LinkDecision d=new LinkDecision();
        for (String reason:new String[]{"timeout","dns","route","connect"}) {
            d.reset();
            check(d.evaluate(reason,"timeout",true,false,false,10,-1),"retry");
            check(d.evaluate(reason,"connect",true,false,false,200,-1),"retry");
            check(d.evaluate(reason,"route",true,false,false,16000,-1),"report");
            check(d.evaluate(reason,"dns",true,false,false,40000,16000),"retry");
            check(d.evaluate(reason,"dns",true,false,false,65000,16000),"cooldown");
            check(d.evaluate(reason,"dns",true,false,false,625000,16000),"retry");
            check(d.evaluate(reason,"dns",true,false,false,642000,16000),"report");
        }
        for(String other:new String[]{"unknown","tls","protocol","other","skip","unconfigured"}) {
            check(d.evaluate("dns",other,true,false,false,30000,-1),"inconclusive");
            check(d.evaluate(other,"timeout",true,false,false,60000,-1),"inconclusive");
        }
        check(d.evaluate("timeout","timeout",true,false,false,10000,-1),"retry");
        d.reset(); // changed network
        check(d.evaluate("timeout","timeout",true,false,false,30000,-1),"retry");
        check(d.evaluate("dns","ok",true,false,false,55000,-1),"server_only");
        check(d.evaluate("timeout","timeout",true,false,false,70000,-1),"retry");
        check(d.evaluate("ok","skip",true,false,false,95000,-1),"ok");
        check(d.evaluate("timeout","timeout",true,false,false,115000,-1),"retry");
        check(d.evaluate("timeout","timeout",true,false,false,305000,-1),"retry");
        check(d.evaluate("timeout","timeout",false,false,false,325000,-1),"inconclusive");
        check(d.evaluate("timeout","timeout",true,true,false,345000,-1),"restricted");
        check(d.evaluate("timeout","timeout",true,false,true,375000,-1),"restricted");
        System.out.println("Network recovery policy assertions passed: "+checks);
    }
}
