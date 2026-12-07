package com.reducednonsense.yomremote;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public final class FileChooserSupportTest {
    private static final String[] GALLERY_ACCEPT = {
            "image/*", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic"
    };
    private static final String[] FILES_ACCEPT = {
            ".txt", ".md", ".log", ".json", ".yaml", ".yml", ".csv", ".pdf",
            ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic"
    };

    @Test
    public void galleryAcceptIsPhotosNotABrokenMixedType() {
        assertEquals(FileChooserSupport.Kind.PHOTOS, FileChooserSupport.kind(GALLERY_ACCEPT));
        assertTrue(FileChooserSupport.imagesOnly(GALLERY_ACCEPT));
    }

    @Test
    public void filesAcceptIsDocumentsEvenWhenImagesAreAllowed() {
        assertEquals(FileChooserSupport.Kind.FILES, FileChooserSupport.kind(FILES_ACCEPT));
        assertFalse(FileChooserSupport.imagesOnly(FILES_ACCEPT));
    }

    @Test
    public void mapsExtensionsToOpenableMimeTypesInsteadOfRawDots() {
        String[] mimes = FileChooserSupport.mimeTypes(FILES_ACCEPT);
        assertTrue(contains(mimes, "text/plain"));
        assertTrue(contains(mimes, "application/pdf"));
        assertTrue(contains(mimes, "image/png"));
        assertFalse(contains(mimes, ".txt"));
        assertFalse(contains(mimes, ".pdf"));
    }

    @Test
    public void galleryMimeTypesStayImages() {
        assertArrayEquals(
                new String[] {"image/*"},
                FileChooserSupport.mimeTypes(GALLERY_ACCEPT));
    }

    @Test
    public void galleryUsesTheWorkingDocumentPickerNotPhotos() {
        // Chrome/WebView Photos (ACTION_PICK_IMAGES / GET_CONTENT image/*)
        // does not populate input.files. Files/OPEN_DOCUMENT does — that is
        // the path the owner had to use. Gallery must use the same action,
        // filtered to images.
        assertEquals(
                android.content.Intent.ACTION_OPEN_DOCUMENT,
                FileChooserSupport.action(GALLERY_ACCEPT));
        assertEquals("image/*", FileChooserSupport.type(GALLERY_ACCEPT));
        assertFalse(FileChooserSupport.usesPhotoPicker(GALLERY_ACCEPT));
    }

    @Test
    public void filesUsesDocumentPickerForAnyOpenableType() {
        assertEquals(
                android.content.Intent.ACTION_OPEN_DOCUMENT,
                FileChooserSupport.action(FILES_ACCEPT));
        assertEquals("*/*", FileChooserSupport.type(FILES_ACCEPT));
    }

    @Test
    public void emptyAcceptFallsBackToAnyOpenableFile() {
        assertEquals(FileChooserSupport.Kind.FILES, FileChooserSupport.kind());
        assertArrayEquals(new String[] {"*/*"}, FileChooserSupport.mimeTypes());
    }

    @Test
    public void androidShellClicksHiddenFileInputsBecauseLabelsDoNot() {
        String js = FileChooserSupport.attachPickerJs();
        assertTrue(js.contains("label.attach-menu-item"));
        assertTrue(js.contains("input.click()"));
        assertTrue(js.contains("type!=='file'"));
    }

    @Test
    public void androidShellDoesNotPinChatHeaderWhenToolbarIsBottom() {
        String js = DevAuth.toolbarFixJs();
        assertFalse(js.contains("grid-template-areas"));
        // The page styles Stop; the shell must not override it.
        assertFalse(js.contains(".btn-stop-bubble"));
    }

    @Test
    public void galleryAlwaysRequestsMultipleFiles() {
        assertTrue(FileChooserSupport.forceMultiple(GALLERY_ACCEPT, false));
        assertTrue(FileChooserSupport.forceMultiple(GALLERY_ACCEPT, true));
        assertTrue(FileChooserSupport.forceMultiple(FILES_ACCEPT, false));
        assertTrue(FileChooserSupport.forceMultiple(FILES_ACCEPT, true));
    }

    @Test
    public void galleryKeepsEveryPickedContentUriNotJustTheFirst() {
        assertEquals(2, FileChooserSupport.pickedCount("content://media/1", 2));
        assertEquals(1, FileChooserSupport.pickedCount("content://media/1", 0));
        assertEquals(5, FileChooserSupport.pickedCount(null, 9));
        assertEquals(0, FileChooserSupport.pickedCount(null, 0));
    }

    @Test
    public void chatPathsAreDetectedForCombinedToolbar() {
        assertTrue(EndpointUrls.isChatPath("http://127.0.0.2:8765/c/abc"));
        assertFalse(EndpointUrls.isChatPath("http://127.0.0.2:8765/"));
        assertFalse(EndpointUrls.isChatPath("https://127.0.0.3/fleet"));
    }

    private static boolean contains(String[] values, String needle) {
        for (String value : values) {
            if (needle.equals(value)) return true;
        }
        return false;
    }
}
