// Synthetic test API shape, independently implemented for local tests only.
package android.os;
public class Handler {
 static final class Entry {final Runnable runnable;final long when,order;final Looper looper;
 Entry(Runnable r,long w,Looper l,long n){runnable=r;when=w;looper=l;order=n;}}
 private static final java.util.List<Entry> QUEUE=new java.util.ArrayList<>();private static long sequence;
 public final Looper looper;public static boolean reject;
 public Handler(Looper value){if(value==null)throw new IllegalArgumentException();looper=value;}
 public boolean post(Runnable task){return postDelayed(task,0);}
 public boolean postDelayed(Runnable task,long delay){synchronized(QUEUE){if(reject)return false;
 QUEUE.add(new Entry(task,SystemClock.time+delay,looper,++sequence));QUEUE.notifyAll();return true;}}
 public void removeCallbacks(Runnable task){synchronized(QUEUE){QUEUE.removeIf(e->e.runnable==task);}}
 public static void drain(){for(;;){Entry chosen=null;synchronized(QUEUE){
 for(Entry e:QUEUE)if(e.when<=SystemClock.time&&(chosen==null||e.when<chosen.when||e.when==chosen.when&&e.order<chosen.order))chosen=e;
 if(chosen==null)return;QUEUE.remove(chosen);}Looper old=Looper.myLooper();Looper.bind(chosen.looper);
 try{chosen.runnable.run();}finally{Looper.bind(old);}}}
 public static void awaitDue()throws Exception{long stop=System.nanoTime()+2000000000L;synchronized(QUEUE){
 for(;;){for(Entry e:QUEUE)if(e.when<=SystemClock.time)return;if(System.nanoTime()>stop)throw new AssertionError("no callback posted");QUEUE.wait(20);}}}
}