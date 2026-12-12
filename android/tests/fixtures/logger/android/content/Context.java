// Synthetic test fixture; no vendor implementation or live account data.
package android.content;
import java.io.File;import java.util.concurrent.CountDownLatch;
public class Context {public final File dir;public volatile int calls;public volatile boolean fail;
 public CountDownLatch entered,release;public Context(File d){dir=d;}
 public File getFilesDir(){calls++;if(entered!=null)entered.countDown();
 if(release!=null)try{release.await();}catch(InterruptedException e){throw new RuntimeException(e);}
 if(fail)throw new RuntimeException("simulated local I/O failure, token=NEVER_PRINT");return dir;}}

