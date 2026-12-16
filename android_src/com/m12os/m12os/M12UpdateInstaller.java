package com.m12os.m12os;

import android.app.Activity;
import android.content.ClipData;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import androidx.core.content.FileProvider;
import java.io.File;
import java.io.FileInputStream;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Locale;
import java.util.Set;

/** Explicit, verified in-place APK updates. Android owns the confirmation UI. */
public final class M12UpdateInstaller {
    private M12UpdateInstaller() {}

    private static Set<Signature> signers(PackageInfo info) {
        Signature[] values;
        if (Build.VERSION.SDK_INT >= 28) {
            values = info.signingInfo == null ? null : info.signingInfo.getApkContentsSigners();
        } else {
            values = info.signatures;
        }
        return values == null ? new HashSet<>() : new HashSet<>(Arrays.asList(values));
    }

    private static long versionCode(PackageInfo info) {
        return Build.VERSION.SDK_INT >= 28 ? info.getLongVersionCode() : info.versionCode;
    }

    private static String sha256(File file) throws Exception {
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        byte[] buffer = new byte[1024 * 1024];
        try (FileInputStream f = new FileInputStream(file)) {
            int count;
            while ((count = f.read(buffer)) != -1) {
                digest.update(buffer, 0, count);
            }
        }
        StringBuilder result = new StringBuilder(64);
        for (byte value : digest.digest()) {
            result.append(String.format(Locale.US, "%02x", value & 0xff));
        }
        return result.toString();
    }

    private static File checkedFile(Activity activity, String path, String version, String expected)
            throws Exception {
        File directory = new File(activity.getCacheDir(), "m12_updates").getCanonicalFile();
        File apk = new File(path).getCanonicalFile();
        if (!directory.equals(apk.getParentFile()) || !apk.isFile()
                || !apk.getName().equals("m12os-" + version + "-arm64-v8a-debug.apk")) {
            throw new SecurityException("APK is not in the approved update cache.");
        }
        if (!expected.matches("[a-fA-F0-9]{64}") || !sha256(apk).equalsIgnoreCase(expected)) {
            throw new SecurityException("APK checksum mismatch.");
        }
        PackageManager pm = activity.getPackageManager();
        int flags = Build.VERSION.SDK_INT >= 28
                ? PackageManager.GET_SIGNING_CERTIFICATES : PackageManager.GET_SIGNATURES;
        PackageInfo installed = pm.getPackageInfo(activity.getPackageName(), flags);
        PackageInfo candidate = pm.getPackageArchiveInfo(apk.getAbsolutePath(), flags);
        if (candidate == null || !activity.getPackageName().equals(candidate.packageName)
                || !version.equals(candidate.versionName)
                || versionCode(candidate) <= versionCode(installed)) {
            throw new SecurityException("Wrong package, version or non-increasing version code.");
        }
        Set<Signature> trusted = signers(installed);
        if (trusted.isEmpty() || !trusted.equals(signers(candidate))) {
            throw new SecurityException("APK signing certificate differs from installed M12 OS.");
        }
        return apk;
    }

    public static void verify(Activity activity, String path, String version, String checksum)
            throws Exception {
        checkedFile(activity, path, version, checksum);
    }

    /** Must be called on the foreground UI thread after the data snapshot. */
    public static String launchInstaller(Activity activity, String path,
                                          String version, String checksum) throws Exception {
        File apk = checkedFile(activity, path, version, checksum);
        if (Build.VERSION.SDK_INT >= 26 && !activity.getPackageManager().canRequestPackageInstalls()) {
            Intent settings = new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:" + activity.getPackageName()));
            activity.startActivity(settings);
            return "permission";
        }
        Uri uri = FileProvider.getUriForFile(activity,
                activity.getPackageName() + ".m12updates", apk);
        Intent install = new Intent(Intent.ACTION_VIEW);
        install.setDataAndType(uri, "application/vnd.android.package-archive");
        install.setClipData(ClipData.newRawUri("M12 OS update", uri));
        install.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
        activity.startActivity(install);
        return "installer";
    }
}
