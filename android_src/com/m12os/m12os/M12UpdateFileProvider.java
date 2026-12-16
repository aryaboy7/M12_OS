package com.m12os.m12os;

/** Shares only the verified APK cache, never notes, camera files or backups. */
public final class M12UpdateFileProvider extends androidx.core.content.FileProvider {
    public M12UpdateFileProvider() {
        super();
    }
}
