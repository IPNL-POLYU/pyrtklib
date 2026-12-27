#pragma once
/* RTKLIB keeps UTF-8 paths in its existing char buffers. Convert at the
 * Windows filesystem boundary, without changing Python's locale or cwd. */
#include <winsock2.h>
#include <windows.h>
#include <stdio.h>
#include <string.h>
#include <wchar.h>

static int pyrtk_wpath(const char *name, wchar_t *path)
{
    wchar_t full[2048];
    DWORD n;
    /* Old callers may supply bytes in the Windows ANSI code page. */
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, name, -1, path, 2048) &&
        !MultiByteToWideChar(CP_ACP, 0, name, -1, path, 2048)) return 0;
    for (wchar_t *p = path; *p; ++p) if (*p == L'/') *p = L'\\';
    if (!*path || !wcsncmp(path, L"\\\\?\\", 4) || !wcsncmp(path, L"\\\\.\\", 4)) return 1;
    n = GetFullPathNameW(path, 2048, full, NULL);
    if (n >= 2040) return 0;
    if (n >= MAX_PATH - 12) {
        if (!wcsncmp(full, L"\\\\", 2))
            wcscat(wcscpy(path, L"\\\\?\\UNC\\"), full + 2);
        else
            wcscat(wcscpy(path, L"\\\\?\\"), full);
    }
    return 1;
}

static FILE *pyrtk_fopen(const char *name, const char *mode)
{
    wchar_t path[2048], flags[64];
    if (!pyrtk_wpath(name, path) ||
        !MultiByteToWideChar(CP_UTF8, 0, mode, -1, flags, 64)) return NULL;
    return _wfopen(path, flags);
}

/* Use the same wildcard rules for reads and diagnostics. Windows treats
 * brackets literally and may return directories alongside files. */
static HANDLE pyrtk_first_file(const wchar_t *pattern, WIN32_FIND_DATAW *entry)
{
    HANDLE h = FindFirstFileW(pattern, entry);
    if (h == INVALID_HANDLE_VALUE) return h;
    while (entry->dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) {
        if (!FindNextFileW(h, entry)) {
            FindClose(h);
            SetLastError(ERROR_FILE_NOT_FOUND);
            return INVALID_HANDLE_VALUE;
        }
    }
    return h;
}

#ifndef __cplusplus
static int pyrtk_remove(const char *name)
{
    wchar_t path[2048];
    return pyrtk_wpath(name, path) ? _wremove(path) : -1;
}

static BOOL pyrtk_mkdir(const char *name, LPSECURITY_ATTRIBUTES attrs)
{
    wchar_t path[2048];
    return pyrtk_wpath(name, path) && CreateDirectoryW(path, attrs);
}

/* Keep RTKLIB's relative path prefix and sort order. Each result buffer in
 * expath holds 1024 bytes, including the terminator. */
static int pyrtk_expand(const char *pattern, char **paths, int limit)
{
    wchar_t wide[2048];
    WIN32_FIND_DATAW entry;
    HANDLE h;
    int n = 0;
    const char *sep = strrchr(pattern, '\\');
    size_t prefix = sep ? (size_t)(sep + 1 - pattern) : 0;
    if (limit <= 0 || strlen(pattern) >= 1024) return 0;
    if (!strpbrk(pattern, "*?")) {
        strcpy(paths[0], pattern);
        return 1;
    }
    if (!pyrtk_wpath(pattern, wide)) return 0;
    h = pyrtk_first_file(wide, &entry);
    if (h == INVALID_HANDLE_VALUE) return 0;
    do {
        if (entry.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) continue;
        memcpy(paths[n], pattern, prefix);
        if (!WideCharToMultiByte(CP_UTF8, 0, entry.cFileName, -1, paths[n] + prefix,
                                 (int)(1024 - prefix), NULL, NULL)) {
            n = 0;
            break;
        }
        ++n;
    } while (n < limit && FindNextFileW(h, &entry));
    FindClose(h);
    return n;
}

#define fopen pyrtk_fopen
#define remove pyrtk_remove
#undef CreateDirectory
#define CreateDirectory pyrtk_mkdir
#endif
