package com.reducednonsense.yomremote;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * A small JSON reader for the notify frames. Unit tests run without the
 * Android {@code org.json} stubs, which throw on the JVM.
 */
final class JsonLite {
    private final String text;
    private int index;

    private JsonLite(String text) {
        this.text = text == null ? "" : text;
    }

    static Object parse(String text) {
        JsonLite parser = new JsonLite(text);
        Object value = parser.readValue();
        parser.skipSpace();
        if (parser.index != parser.text.length()) {
            throw new IllegalArgumentException("trailing JSON");
        }
        return value;
    }

    private Object readValue() {
        skipSpace();
        if (index >= text.length()) {
            throw new IllegalArgumentException("unexpected end");
        }
        char c = text.charAt(index);
        if (c == '{') return readObject();
        if (c == '[') return readArray();
        if (c == '"') return readString();
        if (c == 't') return readLiteral("true", Boolean.TRUE);
        if (c == 'f') return readLiteral("false", Boolean.FALSE);
        if (c == 'n') return readLiteral("null", null);
        if (c == '-' || (c >= '0' && c <= '9')) return readNumber();
        throw new IllegalArgumentException("bad value");
    }

    private Map<String, Object> readObject() {
        index++;
        Map<String, Object> object = new LinkedHashMap<>();
        skipSpace();
        if (peek('}')) {
            index++;
            return object;
        }
        while (index < text.length()) {
            skipSpace();
            if (text.charAt(index) != '"') throw new IllegalArgumentException("expected key");
            String key = readString();
            skipSpace();
            if (!peek(':')) throw new IllegalArgumentException("expected colon");
            index++;
            object.put(key, readValue());
            skipSpace();
            if (peek('}')) {
                index++;
                return object;
            }
            if (!peek(',')) throw new IllegalArgumentException("expected comma");
            index++;
        }
        throw new IllegalArgumentException("unclosed object");
    }

    private List<Object> readArray() {
        index++;
        List<Object> list = new ArrayList<>();
        skipSpace();
        if (peek(']')) {
            index++;
            return list;
        }
        while (index < text.length()) {
            list.add(readValue());
            skipSpace();
            if (peek(']')) {
                index++;
                return list;
            }
            if (!peek(',')) throw new IllegalArgumentException("expected comma");
            index++;
        }
        throw new IllegalArgumentException("unclosed array");
    }

    private String readString() {
        index++;
        StringBuilder out = new StringBuilder();
        while (index < text.length()) {
            char c = text.charAt(index++);
            if (c == '"') return out.toString();
            if (c == '\\') {
                if (index >= text.length()) throw new IllegalArgumentException("bad escape");
                char esc = text.charAt(index++);
                switch (esc) {
                    case '"':
                    case '\\':
                    case '/':
                        out.append(esc);
                        break;
                    case 'b':
                        out.append('\b');
                        break;
                    case 'f':
                        out.append('\f');
                        break;
                    case 'n':
                        out.append('\n');
                        break;
                    case 'r':
                        out.append('\r');
                        break;
                    case 't':
                        out.append('\t');
                        break;
                    case 'u':
                        if (index + 4 > text.length()) throw new IllegalArgumentException("bad unicode");
                        int code = Integer.parseInt(text.substring(index, index + 4), 16);
                        out.append((char) code);
                        index += 4;
                        break;
                    default:
                        throw new IllegalArgumentException("bad escape");
                }
            } else if (c < 0x20) {
                throw new IllegalArgumentException("raw control");
            } else {
                out.append(c);
            }
        }
        throw new IllegalArgumentException("unclosed string");
    }

    private String readNumber() {
        int start = index;
        if (peek('-')) index++;
        while (index < text.length()) {
            char c = text.charAt(index);
            if ((c >= '0' && c <= '9') || c == '.' || c == 'e' || c == 'E' || c == '+' || c == '-') {
                index++;
            } else {
                break;
            }
        }
        if (start == index) throw new IllegalArgumentException("bad number");
        return text.substring(start, index);
    }

    private Object readLiteral(String word, Object value) {
        if (!text.startsWith(word, index)) throw new IllegalArgumentException("bad literal");
        index += word.length();
        return value;
    }

    private void skipSpace() {
        while (index < text.length()) {
            char c = text.charAt(index);
            if (c == ' ' || c == '\n' || c == '\r' || c == '\t') index++;
            else break;
        }
    }

    private boolean peek(char c) {
        return index < text.length() && text.charAt(index) == c;
    }
}
