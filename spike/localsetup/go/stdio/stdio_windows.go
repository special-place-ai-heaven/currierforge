package stdio

import "golang.org/x/sys/windows"

func init() {
	for _, stream := range []uint32{windows.STD_INPUT_HANDLE, windows.STD_OUTPUT_HANDLE, windows.STD_ERROR_HANDLE} {
		if _, err := windows.GetStdHandle(stream); err == nil {
			continue
		}
		if null, err := windows.Open("NUL", windows.O_RDWR, 0); err == nil {
			windows.SetStdHandle(stream, null)
		}
	}
}
