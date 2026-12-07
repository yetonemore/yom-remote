package com.reducednonsense.yomremote;

import android.os.Build;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

final class PairingClient {
    private PairingClient() {}

    static PairingResult pair(String baseUrl, String code, String deviceName) {
        String payload = "{\"code\":\"" + jsonEscape(code) + "\",\"device_name\":\""
                + jsonEscape(deviceName) + "\"}";
        return request("POST", EndpointUrls.pairUrl(baseUrl), "application/json", payload, false, false);
    }

    static PairingResult login(String baseUrl, String token) {
        String payload = "token=" + formEscape(token);
        return request("POST", EndpointUrls.authUrl(baseUrl),
                "application/x-www-form-urlencoded", payload, true, true);
    }

    static String deviceName() {
        String model = Build.MODEL == null ? "" : Build.MODEL.trim();
        return model.isEmpty() ? "Android" : model;
    }

    private static PairingResult request(
            String method,
            String url,
            String contentType,
            String body,
            boolean acceptRedirect,
            boolean login) {
        HttpURLConnection connection = null;
        try {
            connection = (HttpURLConnection) new URL(url).openConnection();
            connection.setConnectTimeout(8000);
            connection.setReadTimeout(8000);
            connection.setInstanceFollowRedirects(false);
            connection.setRequestMethod(method);
            connection.setDoOutput(true);
            connection.setRequestProperty("Content-Type", contentType);
            connection.setRequestProperty("Accept", "application/json");
            connection.setRequestProperty("Connection", "close");
            byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
            connection.setFixedLengthStreamingMode(bytes.length);
            try (OutputStream output = connection.getOutputStream()) {
                output.write(bytes);
            }
            int status = connection.getResponseCode();
            if (acceptRedirect && status >= 300 && status < 400) {
                String cookie = header(connection, "Set-Cookie");
                String cookieValue = PairingResult.cookieValue(cookie);
                if (!cookieValue.isEmpty()) {
                    return new PairingResult(true, true, false, false, "", cookieValue, "");
                }
            }
            String responseBody = readBody(connection, status);
            return login
                    ? PairingResult.parseLogin(status, responseBody, header(connection, "Set-Cookie"))
                    : PairingResult.parse(status, responseBody, header(connection, "Set-Cookie"));
        } catch (Exception error) {
            return PairingResult.fromThrowable(error);
        } finally {
            if (connection != null) connection.disconnect();
        }
    }

    private static String header(HttpURLConnection connection, String name) {
        String value = connection.getHeaderField(name);
        return value == null ? "" : value;
    }

    private static String readBody(HttpURLConnection connection, int status) throws IOException {
        InputStream stream = status >= 400 ? connection.getErrorStream() : connection.getInputStream();
        if (stream == null) {
            stream = connection.getErrorStream();
        }
        if (stream == null) return "";
        ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        byte[] chunk = new byte[2048];
        int read;
        int total = 0;
        while ((read = stream.read(chunk)) != -1) {
            buffer.write(chunk, 0, read);
            total += read;
            if (total > 32_768) break;
        }
        return buffer.toString("UTF-8");
    }

    private static String jsonEscape(String value) {
        if (value == null) return "";
        return value.replace("\\", "\\\\").replace("\"", "\\\"");
    }

    private static String formEscape(String value) {
        if (value == null) return "";
        StringBuilder encoded = new StringBuilder();
        for (byte unit : value.getBytes(StandardCharsets.UTF_8)) {
            int ch = unit & 0xff;
            if ((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z')
                    || (ch >= '0' && ch <= '9') || ch == '-' || ch == '_' || ch == '.' || ch == '*') {
                encoded.append((char) ch);
            } else if (ch == ' ') {
                encoded.append('+');
            } else {
                encoded.append('%');
                encoded.append("0123456789ABCDEF".charAt(ch >> 4));
                encoded.append("0123456789ABCDEF".charAt(ch & 15));
            }
        }
        return encoded.toString();
    }
}
