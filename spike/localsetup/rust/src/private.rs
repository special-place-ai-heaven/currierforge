#[cfg(unix)]
mod system {
    use std::fs::{self, DirBuilder, OpenOptions};
    use std::io;
    use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
    use std::path::Path;

    unsafe extern "C" {
        safe fn geteuid() -> u32;
    }

    pub fn make_parents(path: &Path) -> io::Result<()> {
        DirBuilder::new().recursive(true).mode(0o700).create(path)
    }

    pub fn make_directory(path: &Path) -> io::Result<()> {
        DirBuilder::new().mode(0o700).create(path)
    }

    pub fn make_file(path: &Path) -> io::Result<()> {
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(path)
            .map(drop)
    }

    pub fn is_private(path: &Path, directory: bool) -> io::Result<bool> {
        let info = fs::symlink_metadata(path)?;
        let (kind, mode) = if directory {
            (info.is_dir(), 0o700)
        } else {
            (info.is_file(), 0o600)
        };
        Ok(kind && info.mode() & 0o777 == mode && info.uid() == geteuid())
    }
}

#[cfg(windows)]
mod system {
    use std::ffi::c_void;
    use std::fs;
    use std::io;
    use std::os::windows::ffi::OsStrExt;
    use std::path::Path;
    use std::ptr::null_mut;

    use windows_sys::Win32::Foundation::{
        CloseHandle, GENERIC_WRITE, HANDLE, INVALID_HANDLE_VALUE, LocalFree,
    };
    use windows_sys::Win32::Security::Authorization::{
        ConvertSecurityDescriptorToStringSecurityDescriptorW, ConvertSidToStringSidW,
        ConvertStringSecurityDescriptorToSecurityDescriptorW, GetNamedSecurityInfoW,
        SDDL_REVISION_1, SE_FILE_OBJECT,
    };
    use windows_sys::Win32::Security::{
        DACL_SECURITY_INFORMATION, GetTokenInformation, OWNER_SECURITY_INFORMATION,
        SECURITY_ATTRIBUTES, TOKEN_QUERY, TOKEN_USER, TokenUser,
    };
    use windows_sys::Win32::Storage::FileSystem::{
        CREATE_NEW, CreateDirectoryW, CreateFileW, FILE_ATTRIBUTE_NORMAL, FILE_SHARE_DELETE,
        FILE_SHARE_READ, FILE_SHARE_WRITE,
    };
    use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};

    struct Allocated(*mut c_void);

    impl Drop for Allocated {
        fn drop(&mut self) {
            unsafe { LocalFree(self.0) };
        }
    }

    fn wide(path: &Path) -> Vec<u16> {
        path.as_os_str().encode_wide().chain([0]).collect()
    }

    fn succeeded(result: i32) -> io::Result<()> {
        if result == 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }

    fn take_string(text: *mut u16) -> String {
        let owned = Allocated(text.cast());
        let mut length = 0;
        unsafe {
            while *text.add(length) != 0 {
                length += 1;
            }
            let result = String::from_utf16_lossy(std::slice::from_raw_parts(text, length));
            drop(owned);
            result
        }
    }

    fn account() -> io::Result<String> {
        let mut token: HANDLE = null_mut();
        let mut buffer = [0u64; 32];
        let mut length = 0;
        let mut text = null_mut();
        unsafe {
            succeeded(OpenProcessToken(
                GetCurrentProcess(),
                TOKEN_QUERY,
                &mut token,
            ))?;
            let found = succeeded(GetTokenInformation(
                token,
                TokenUser,
                buffer.as_mut_ptr().cast(),
                size_of_val(&buffer) as u32,
                &mut length,
            ));
            CloseHandle(token);
            found?;
            succeeded(ConvertSidToStringSidW(
                (*buffer.as_ptr().cast::<TOKEN_USER>()).User.Sid,
                &mut text,
            ))?;
        }
        Ok(take_string(text))
    }

    fn private_descriptor(directory: bool) -> io::Result<Allocated> {
        let (account, inherit) = (account()?, if directory { "OICI" } else { "" });
        let text = format!("O:{account}D:P(A;{inherit};FA;;;{account})\0")
            .encode_utf16()
            .collect::<Vec<_>>();
        let mut descriptor = null_mut();
        succeeded(unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                text.as_ptr(),
                SDDL_REVISION_1,
                &mut descriptor,
                null_mut(),
            )
        })?;
        Ok(Allocated(descriptor))
    }

    fn describe(descriptor: &Allocated) -> io::Result<String> {
        let mut text = null_mut();
        succeeded(unsafe {
            ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor.0,
                SDDL_REVISION_1,
                OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
                &mut text,
                null_mut(),
            )
        })?;
        Ok(take_string(text))
    }

    fn attributes(descriptor: &Allocated) -> SECURITY_ATTRIBUTES {
        SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: descriptor.0,
            bInheritHandle: 0,
        }
    }

    pub fn make_parents(path: &Path) -> io::Result<()> {
        fs::create_dir_all(path)
    }

    pub fn make_directory(path: &Path) -> io::Result<()> {
        let descriptor = private_descriptor(true)?;
        succeeded(unsafe { CreateDirectoryW(wide(path).as_ptr(), &attributes(&descriptor)) })
    }

    pub fn make_file(path: &Path) -> io::Result<()> {
        let descriptor = private_descriptor(false)?;
        let handle = unsafe {
            CreateFileW(
                wide(path).as_ptr(),
                GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                &attributes(&descriptor),
                CREATE_NEW,
                FILE_ATTRIBUTE_NORMAL,
                null_mut(),
            )
        };
        if handle == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }
        succeeded(unsafe { CloseHandle(handle) })
    }

    pub fn is_private(path: &Path, directory: bool) -> io::Result<bool> {
        let info = fs::symlink_metadata(path)?;
        let mut descriptor = null_mut();
        let status = unsafe {
            GetNamedSecurityInfoW(
                wide(path).as_ptr(),
                SE_FILE_OBJECT,
                OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
                null_mut(),
                null_mut(),
                null_mut(),
                null_mut(),
                &mut descriptor,
            )
        };
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        let actual = describe(&Allocated(descriptor))?.replacen("D:PAI(", "D:P(", 1);
        let kind = if directory {
            info.is_dir()
        } else {
            info.is_file()
        };
        Ok(kind && actual == describe(&private_descriptor(directory)?)?)
    }
}

pub use system::*;
