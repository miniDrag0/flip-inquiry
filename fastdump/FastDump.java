import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.io.Writer;
import java.lang.reflect.Method;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;

/**
 * Keeps one UiAutomation connection open and prints the current screen on demand.
 * uiautomator dump spends most of its time reconnecting; this process connects once.
 *
 * Build (Java 11+, Android build-tools):
 *   javac --release 11 -d /tmp/fastdump-classes fastdump/FastDump.java
 *   d8 --min-api 26 --output /tmp/fastdump-out /tmp/fastdump-classes/FastDump.class
 *   cp /tmp/fastdump-out/classes.dex fastdump/fastdump.dex
 *
 * Run with both this dex and Android's uiautomator.jar on CLASSPATH.
 */
public class FastDump {
    static final String VERSION = "4";
    static final int PORT = 27183;

    static Method getText;
    static Method getDesc;
    static Method getHint;
    static Method getChildCount;
    static Method getChild;
    static Method isClickable;
    static Method isEnabled;
    static Method getClassName;
    static Method getBounds;
    static Method recycle;
    static Class<?> rectClass;

    public static void main(String[] args) throws Exception {
        if (args.length != 1 || args[0].length() < 24) {
            throw new IllegalArgumentException("token wajib");
        }
        String token = args[0];
        Object wrapper = Class.forName("com.android.uiautomator.core.UiAutomationShellWrapper")
            .getDeclaredConstructor()
            .newInstance();
        wrapper.getClass().getMethod("connect").invoke(wrapper);
        Object automation = wrapper.getClass().getMethod("getUiAutomation").invoke(wrapper);
        Method getRoot = automation.getClass().getMethod("getRootInActiveWindow");

        ServerSocket server = new ServerSocket(PORT, 8, InetAddress.getByName("127.0.0.1"));
        int pid = (Integer) Class.forName("android.os.Process").getMethod("myPid").invoke(null);
        System.out.println("READY " + VERSION + " " + pid);
        System.out.flush();

        while (true) {
            Socket socket = server.accept();
            socket.setSoTimeout(8000);
            try {
                BufferedReader in = new BufferedReader(new InputStreamReader(socket.getInputStream(), "UTF-8"));
                Writer out = new OutputStreamWriter(socket.getOutputStream(), "UTF-8");
                String line = in.readLine();
                String prefix = token + " ";
                if (line == null || !line.startsWith(prefix)) {
                    out.write("ERROR forbidden\n.\n");
                    out.flush();
                    continue;
                }
                String command = line.substring(prefix.length()).trim();
                if ("version".equals(command)) {
                    out.write("VERSION " + VERSION + "\n.\n");
                    out.flush();
                    continue;
                }
                if (!"dump".equals(command)) {
                    out.write("ERROR perintah\n.\n");
                    out.flush();
                    continue;
                }
                Object root = null;
                for (int attempt = 0; attempt < 20 && root == null; attempt++) {
                    root = getRoot.invoke(automation);
                    if (root == null) {
                        Thread.sleep(25);
                    }
                }
                if (root == null) {
                    out.write("ERROR layar kosong\n.\n");
                    out.flush();
                    continue;
                }
                prepare(root.getClass());
                StringBuilder body = new StringBuilder(8192);
                dump(root, body);
                out.write(body.toString());
                out.write(".\n");
                out.flush();
            } catch (Exception error) {
                try {
                    Writer out = new OutputStreamWriter(socket.getOutputStream(), "UTF-8");
                    out.write("ERROR " + error.getClass().getSimpleName() + "\n.\n");
                    out.flush();
                } catch (Exception ignored) {
                    // Klien sudah menutup socket.
                }
            } finally {
                socket.close();
            }
        }
    }

    static void prepare(Class<?> nodeClass) throws Exception {
        if (getText != null) {
            return;
        }
        getText = nodeClass.getMethod("getText");
        getDesc = nodeClass.getMethod("getContentDescription");
        try {
            getHint = nodeClass.getMethod("getHintText");
        } catch (NoSuchMethodException ignored) {
            getHint = null;
        }
        getChildCount = nodeClass.getMethod("getChildCount");
        getChild = nodeClass.getMethod("getChild", int.class);
        isClickable = nodeClass.getMethod("isClickable");
        isEnabled = nodeClass.getMethod("isEnabled");
        getClassName = nodeClass.getMethod("getClassName");
        rectClass = Class.forName("android.graphics.Rect");
        getBounds = nodeClass.getMethod("getBoundsInScreen", rectClass);
        recycle = nodeClass.getMethod("recycle");
    }

    static void dump(Object node, StringBuilder out) throws Exception {
        if (node == null) {
            return;
        }
        try {
            Object rect = rectClass.getDeclaredConstructor().newInstance();
            getBounds.invoke(node, rect);
            int left = rectClass.getField("left").getInt(rect);
            int top = rectClass.getField("top").getInt(rect);
            int right = rectClass.getField("right").getInt(rect);
            int bottom = rectClass.getField("bottom").getInt(rect);
            String text = value(getText.invoke(node));
            String desc = value(getDesc.invoke(node));
            String hint = getHint == null ? "" : value(getHint.invoke(node));
            // Baris tanpa tab mentah. Titik sendirian hanya penutup jawaban.
            if (!text.isEmpty() || !desc.isEmpty() || !hint.isEmpty() || (Boolean) isClickable.invoke(node)) {
                out.append(esc(text)).append('\t')
                    .append(esc(desc)).append('\t')
                    .append(left).append('\t').append(top).append('\t')
                    .append(right).append('\t').append(bottom).append('\t')
                    .append((Boolean) isClickable.invoke(node) ? '1' : '0').append('\t')
                    .append((Boolean) isEnabled.invoke(node) ? '1' : '0').append('\t')
                    .append(esc(value(getClassName.invoke(node)))).append('\t')
                    .append(esc(hint)).append('\n');
            }
            int count = (Integer) getChildCount.invoke(node);
            for (int index = 0; index < count; index++) {
                dump(getChild.invoke(node, index), out);
            }
        } finally {
            try {
                recycle.invoke(node);
            } catch (Exception ignored) {
                // Node dari sistem kadang sudah dilepas.
            }
        }
    }

    static String value(Object raw) {
        return raw == null ? "" : String.valueOf(raw);
    }

    static String esc(String raw) {
        return raw.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "");
    }
}
