package com.reducednonsense.yomremote;

import android.app.Activity;
import android.content.ClipData;
import android.content.Intent;
import android.net.Uri;
import android.webkit.WebChromeClient;

import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.Locale;
import java.util.Set;

/**
 * Turns YOMR's hidden Gallery/Files inputs into intents Android can actually
 * resolve. WebView will not open a picker from {@code <label for>} on a 1px
 * input, and the Photos picker does not populate {@code input.files}. Both
 * Gallery and Files use {@code ACTION_OPEN_DOCUMENT}; Gallery is image-only.
 */
final class FileChooserSupport {
    enum Kind {
        PHOTOS,
        FILES
    }

    private FileChooserSupport() {}

    static Kind kind(String... acceptTypes) {
        return imagesOnly(acceptTypes) ? Kind.PHOTOS : Kind.FILES;
    }

    static boolean imagesOnly(String... acceptTypes) {
        boolean sawImage = false;
        for (String token : tokens(acceptTypes)) {
            if (isImageToken(token)) {
                sawImage = true;
                continue;
            }
            return false;
        }
        return sawImage;
    }

    static String[] mimeTypes(String... acceptTypes) {
        if (imagesOnly(acceptTypes)) {
            return new String[] {"image/*"};
        }
        Set<String> mimes = new LinkedHashSet<>();
        for (String token : tokens(acceptTypes)) {
            String mime = mimeFor(token);
            if (mime != null) mimes.add(mime);
        }
        if (mimes.isEmpty()) {
            return new String[] {"*/*"};
        }
        return mimes.toArray(new String[0]);
    }

    static String action(String... acceptTypes) {
        return Intent.ACTION_OPEN_DOCUMENT;
    }

    static String type(String... acceptTypes) {
        return kind(acceptTypes) == Kind.PHOTOS ? "image/*" : "*/*";
    }

    static boolean usesPhotoPicker(String... acceptTypes) {
        return false;
    }

    static boolean forceMultiple(String[] acceptTypes, boolean requestedMultiple) {
        // Gallery and Files both allow up to five. WebView often reports
        // MODE_OPEN even when the input has the multiple attribute.
        return requestedMultiple || kind(acceptTypes) == Kind.PHOTOS || kind(acceptTypes) == Kind.FILES;
    }

    static int pickedCount(String data, int clipCount) {
        if (clipCount > 0) return Math.min(5, clipCount);
        return data == null || data.isEmpty() ? 0 : 1;
    }

    static Uri[] mergeUris(Uri data, Uri[] clipItems) {
        java.util.ArrayList<Uri> uris = new java.util.ArrayList<>();
        if (clipItems != null) {
            for (Uri uri : clipItems) {
                if (uri != null) uris.add(uri);
            }
        }
        if (uris.isEmpty() && data != null) {
            uris.add(data);
        }
        if (uris.isEmpty()) return null;
        int cap = Math.min(5, uris.size());
        Uri[] out = new Uri[cap];
        for (int i = 0; i < cap; i++) out[i] = uris.get(i);
        return out;
    }

    static Uri[] parseResult(int resultCode, Intent data) {
        if (resultCode != Activity.RESULT_OK || data == null) return null;
        Uri[] clip = null;
        ClipData clipData = data.getClipData();
        if (clipData != null && clipData.getItemCount() > 0) {
            clip = new Uri[clipData.getItemCount()];
            for (int i = 0; i < clipData.getItemCount(); i++) {
                clip[i] = clipData.getItemAt(i).getUri();
            }
        }
        return mergeUris(data.getData(), clip);
    }

    static Intent chooserIntent(WebChromeClient.FileChooserParams params) {
        boolean multiple = params != null
                && params.getMode() == WebChromeClient.FileChooserParams.MODE_OPEN_MULTIPLE;
        String[] accept = params == null ? new String[0] : params.getAcceptTypes();
        return chooserIntent(accept, multiple);
    }

    static Intent chooserIntent(String[] acceptTypes, boolean allowMultiple) {
        Kind kind = kind(acceptTypes);
        boolean multiple = forceMultiple(acceptTypes, allowMultiple);
        Intent intent = new Intent(action(acceptTypes));
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType(type(acceptTypes));
        String[] mimes = mimeTypes(acceptTypes);
        if (mimes.length > 1 || (mimes.length == 1 && !mimes[0].equals(type(acceptTypes)))) {
            intent.putExtra(Intent.EXTRA_MIME_TYPES, mimes);
        }
        if (multiple) {
            intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
        }
        intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        return Intent.createChooser(intent, kind == Kind.PHOTOS ? "Choose photos" : "Choose files");
    }

    static Intent fallbackIntent(boolean allowMultiple) {
        Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType("*/*");
        if (allowMultiple) {
            intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
        }
        intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        return Intent.createChooser(intent, "Choose files");
    }

    static String attachPickerJs() {
        return "(function(){"
                + "if(window.__yomrAndroidPicker)return;"
                + "window.__yomrAndroidPicker=true;"
                + "document.addEventListener('click',function(ev){"
                + "var t=ev.target;"
                + "var label=t&&t.closest?t.closest('label.attach-menu-item[for]'):null;"
                + "if(!label)return;"
                + "var input=document.getElementById(label.getAttribute('for'));"
                + "if(!input||input.type!=='file')return;"
                + "ev.preventDefault();ev.stopPropagation();"
                + "try{pickingFile=true;}catch(e){}"
                + "input.click();"
                + "},true);"
                + "})();";
    }

    private static String[] tokens(String... acceptTypes) {
        ArrayList<String> tokens = new ArrayList<>();
        if (acceptTypes == null) return new String[0];
        for (String raw : acceptTypes) {
            if (raw == null) continue;
            String[] parts = raw.split(",");
            for (String part : parts) {
                String token = part.trim().toLowerCase(Locale.ROOT);
                if (!token.isEmpty()) tokens.add(token);
            }
        }
        return tokens.toArray(new String[0]);
    }

    private static boolean isImageToken(String token) {
        return token.equals("image/*")
                || token.startsWith("image/")
                || token.equals(".png")
                || token.equals(".jpg")
                || token.equals(".jpeg")
                || token.equals(".gif")
                || token.equals(".webp")
                || token.equals(".heic")
                || token.equals("png")
                || token.equals("jpg")
                || token.equals("jpeg")
                || token.equals("gif")
                || token.equals("webp")
                || token.equals("heic");
    }

    private static String mimeFor(String token) {
        if (token.contains("/")) return token;
        String ext = token.startsWith(".") ? token : "." + token;
        switch (ext) {
            case ".png":
                return "image/png";
            case ".jpg":
            case ".jpeg":
                return "image/jpeg";
            case ".gif":
                return "image/gif";
            case ".webp":
                return "image/webp";
            case ".heic":
                return "image/heic";
            case ".txt":
            case ".log":
                return "text/plain";
            case ".md":
                return "text/markdown";
            case ".json":
                return "application/json";
            case ".yaml":
            case ".yml":
                return "application/yaml";
            case ".csv":
                return "text/csv";
            case ".pdf":
                return "application/pdf";
            default:
                return null;
        }
    }
}
