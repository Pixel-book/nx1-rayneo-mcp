// Synthetic test API shape, independently implemented for local tests only.
package android.os;
public class Looper {
 private static final ThreadLocal<Looper> CURRENT=new ThreadLocal<>();
 private static final Looper MAIN=new Looper("main");public final String name;
 public Looper(String name){this.name=name;}public static Looper myLooper(){return CURRENT.get();}
 public static Looper getMainLooper(){return MAIN;}public static void bind(Looper looper){CURRENT.set(looper);}
}