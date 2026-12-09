# Android client

Developer Preview Java WebView wrapper for an operator-owned Yet One More Remote bridge. Start with the web app or PWA. Android wrapper source is included; no APK is currently published through GitHub Releases. The agents run on the bridge computer, not on Android. Read [SECURITY](../SECURITY.md) before connecting.

## Build

Requirements: JDK 17, Android SDK platform 36, the Android SDK tools/build tools required by the Gradle plugin, and accepted SDK licenses. The app targets API 35 and supports API 26+. Set `ANDROID_HOME` or create an untracked `local.properties` with your SDK path. Use the included Gradle wrapper; no private signing material is included.

From this directory on Linux/macOS:

```sh
./gradlew --no-daemon testDebugUnitTest lintDebug assembleDebug
```

Windows PowerShell:

```powershell
.\gradlew.bat --no-daemon testDebugUnitTest lintDebug assembleDebug
```

The debug APK is produced under `app/build/outputs/apk/debug/`. Install it on a development device using Android Studio or `adb install -r PATH_TO_APK`. The debug variant uses an application-ID suffix and is not a signed production distribution. For release, provision your own signing process outside the repository, review third-party notices and keep keystores/passwords out of source control. Validate on physical devices; JVM tests alone do not verify WebView, biometrics, notifications or background behavior.

## Connect

Use the endpoint editor to replace the bundled Workstation/Server/Laptop examples with your own bridge address. Loopback addresses point to the Android device itself; they cannot reach your computer unless you deliberately configure a development port forward. Reserved example domains are not services. The optional `YOMG` row points to `https://gateway.example.com`, also a placeholder.

For a normal installation use a valid HTTPS origin, then sign in with the bridge token or an 8-digit pairing code with a 5-minute lifetime (`agent-bridge pair`). Endpoint profiles retain separate WebView cookies. Changing a URL or reinstalling the app may require signing in again. Never embed a real token in Java/XML or a committed debug asset.

## Network and Gateway policy

Release builds trust system certificate authorities and reject cleartext HTTP. Debug builds use a separate development-only network configuration; do not distribute that policy as a security solution. The client must not bypass certificate errors.

Generic bridge URLs can be edited in the app. The optional Gateway Cloudflare Access transfer and notification integration also references the build-time Gateway origin in `EndpointStore`, `NavigationPolicy` and `AccessBrowserSignIn`; changing only a displayed row is not a complete Gateway deployment configuration. Review these paths and their unit tests for your own Gateway origin. Third-party login domains are intentionally separate from bridge origins, and unknown links are not granted bridge privileges.

`android/app/src/debug/assets/dev-auth.json` is a local-only development hook and is ignored. No live credentials, personal endpoint presets, debug certificate fingerprints or signing keys belong in this export.

## Verification scope

Run navigation, URL normalization, sign-in transfer, profile and notification unit tests, lint, and APK assembly. Then check real-device login, invalid certificates, external links, endpoint switching, sleep/reconnect, permission denial and notification behavior. Python/browser tests do not certify Android behavior.
