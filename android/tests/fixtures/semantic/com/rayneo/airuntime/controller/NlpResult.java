// Synthetic test API shape, independently implemented for local tests only.
package com.rayneo.airuntime.controller; public class NlpResult { public NlpResult(){}
private String Sub="";public String getSub(){return Sub;}public void setSub(String v){Sub=v;}
private String DialogId="";public String getDialogId(){return DialogId;}public void setDialogId(String v){DialogId=v;}
private String SessionId="";public String getSessionId(){return SessionId;}public void setSessionId(String v){SessionId=v;}
private String Domain="";public String getDomain(){return Domain;}public void setDomain(String v){Domain=v;}
private String Intent="";public String getIntent(){return Intent;}public void setIntent(String v){Intent=v;}
private int Round=0;public int getRound(){return Round;}public void setRound(int v){Round=v;}
private String Query="";public String getQuery(){return Query;}public void setQuery(String v){Query=v;}
private String Answer="";public String getAnswer(){return Answer;}public void setAnswer(String v){Answer=v;}
private String Spoken="";public String getSpoken(){return Spoken;}public void setSpoken(String v){Spoken=v;}
private boolean Finished=false;public boolean getFinished(){return Finished;}public void setFinished(boolean v){Finished=v;}
private boolean HasNextRound=false;public boolean getHasNextRound(){return HasNextRound;}public void setHasNextRound(boolean v){HasNextRound=v;}
private String RawData="";public String getRawData(){return RawData;}public void setRawData(String v){RawData=v;}
private boolean Offline=false;public boolean getOffline(){return Offline;}public void setOffline(boolean v){Offline=v;}
private NlpCommand Command=null;public NlpCommand getCommand(){return Command;}public void setCommand(NlpCommand v){Command=v;}
}
