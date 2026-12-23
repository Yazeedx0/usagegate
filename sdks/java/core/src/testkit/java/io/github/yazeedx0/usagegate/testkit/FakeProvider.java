package io.github.yazeedx0.usagegate.testkit;

import java.io.BufferedInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.UncheckedIOException;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * An HTTP server that lets a test control every byte of a response, including where the connection
 * breaks. It serves one request per connection.
 */
public final class FakeProvider implements AutoCloseable {
    /** A received request. Its number counts from 1. */
    public record Request(int number, String method, String path, Map<String, String> headers, String body) {}

    /** Writes a raw HTTP response. The connection is closed when it returns. */
    @FunctionalInterface
    public interface Handler {
        void handle(Request request, OutputStream out) throws IOException, InterruptedException;
    }

    private final ServerSocket socket;
    private final ExecutorService threads = Executors.newCachedThreadPool();
    private final Handler handler;
    private final List<Request> requests = new ArrayList<>();

    public FakeProvider(Handler handler) {
        this.handler = handler;
        try {
            socket = new ServerSocket(0, 50, InetAddress.getLoopbackAddress());
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
        threads.execute(this::accept);
    }

    /** Answers every request with the same JSON document. */
    public static FakeProvider answering(int status, String body) {
        return new FakeProvider((request, out) -> json(out, status, body));
    }

    public String host() {
        return "127.0.0.1:" + socket.getLocalPort();
    }

    public String url() {
        return "http://" + host();
    }

    public synchronized List<Request> requests() {
        return List.copyOf(requests);
    }

    private synchronized Request add(String method, String path, Map<String, String> headers, String body) {
        Request request = new Request(requests.size() + 1, method, path, headers, body);
        requests.add(request);
        return request;
    }

    private void accept() {
        while (!socket.isClosed()) {
            try {
                Socket connection = socket.accept();
                threads.execute(() -> serve(connection));
            } catch (IOException closed) {
                return;
            }
        }
    }

    private void serve(Socket connection) {
        try (connection) {
            InputStream in = new BufferedInputStream(connection.getInputStream());
            List<String> start = List.of(line(in).split(" ", -1));
            Map<String, String> headers = new TreeMap<>(String.CASE_INSENSITIVE_ORDER);
            for (String line = line(in); !line.isEmpty(); line = line(in)) {
                int colon = line.indexOf(':');
                headers.put(line.substring(0, colon), line.substring(colon + 1).strip());
            }
            byte[] body = in.readNBytes(Integer.parseInt(headers.getOrDefault("Content-Length", "0")));
            Request request = add(start.get(0), start.get(1), headers, new String(body, StandardCharsets.UTF_8));
            handler.handle(request, connection.getOutputStream());
        } catch (IOException disconnected) {
            // The client went away, which some tests want.
        } catch (InterruptedException stopped) {
            Thread.currentThread().interrupt();
        }
    }

    private static String line(InputStream in) throws IOException {
        StringBuilder text = new StringBuilder();
        for (int c = in.read(); c != '\n'; c = in.read()) {
            if (c < 0) {
                throw new IOException("end of the request");
            }
            if (c != '\r') {
                text.append((char) c);
            }
        }
        return text.toString();
    }

    /** Writes a complete JSON response. Headers have the form "Name: value". */
    public static void json(OutputStream out, int status, String body, String... headers) throws IOException {
        byte[] content = body.getBytes(StandardCharsets.UTF_8);
        write(
                out,
                "HTTP/1.1 " + status + " Status\r\nContent-Type: application/json\r\nX-Request-Id: req_42\r\n"
                        + "Content-Length: " + content.length + "\r\nConnection: close\r\n"
                        + (headers.length == 0 ? "" : String.join("\r\n", headers) + "\r\n") + "\r\n" + body);
    }

    /** Starts an event stream that announces more bytes than it will send if {@code cut} is set. */
    public static void stream(OutputStream out, String events, boolean cut) throws IOException {
        write(
                out,
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nX-Request-Id: req_42\r\n"
                        + (cut ? "Content-Length: 1000000\r\n" : "") + "Connection: close\r\n\r\n" + events);
    }

    public static void write(OutputStream out, String text) throws IOException {
        out.write(text.getBytes(StandardCharsets.UTF_8));
        out.flush();
    }

    /** Formats the data of server-sent events. */
    public static String sse(String... events) {
        return "data: " + String.join("\n\ndata: ", events) + "\n\n";
    }

    @Override
    public void close() {
        try {
            socket.close();
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
        threads.shutdownNow();
    }
}
