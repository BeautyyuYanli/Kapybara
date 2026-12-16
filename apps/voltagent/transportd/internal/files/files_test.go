package files_test

import (
	"bytes"
	"encoding/json"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/textproto"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/BeautyyuYanli/Kapybara/apps/voltagent/transportd/internal/files"
)

func newTestFilesServer(t *testing.T, rootDir, mode string) *httptest.Server {
	t.Helper()
	h, err := files.NewHandler(files.Config{RootDir: rootDir, Mode: mode})
	if err != nil {
		t.Fatalf("NewHandler: %v", err)
	}
	t.Cleanup(func() { _ = h.Close() })
	mux := http.NewServeMux()
	h.RegisterRoutes(mux)
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	return srv
}

func makeMultipartBody(t *testing.T, fieldName, fileName, content string) (*bytes.Buffer, string) {
	t.Helper()
	var body bytes.Buffer
	mw := multipart.NewWriter(&body)
	if fieldName != "" {
		fw, err := mw.CreateFormFile(fieldName, fileName)
		if err != nil {
			t.Fatalf("CreateFormFile: %v", err)
		}
		_, _ = fw.Write([]byte(content))
	}
	_ = mw.Close()
	return &body, mw.FormDataContentType()
}

func TestFilesCRUDStreamingMultipartAndAtomicOverwrite(t *testing.T) {
	root := t.TempDir()
	srv := newTestFilesServer(t, root, files.ModeReadWrite)

	// 1. PUT /v1/files/write without mkdir fails 404 not_found when parent missing.
	{
		req, _ := http.NewRequest(http.MethodPut, srv.URL+"/v1/files/write?path=nested/hello.txt", strings.NewReader("hello"))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("PUT missing parent: %v", err)
		}
		var errBody map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusNotFound || errBody["error"] != "not_found" {
			t.Fatalf("expected 404 not_found without mkdir=true, got status=%d body=%v", resp.StatusCode, errBody)
		}
	}

	// 2. PUT /v1/files/write with mkdir=true creates parents and writes atomically.
	payload := "0123456789abcdef"
	{
		req, _ := http.NewRequest(http.MethodPut, srv.URL+"/v1/files/write?path=nested/hello.txt&mkdir=true", strings.NewReader(payload))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("PUT write: %v", err)
		}
		var wr files.WriteResponse
		if err := json.NewDecoder(resp.Body).Decode(&wr); err != nil {
			t.Fatalf("decode write resp: %v", err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK || wr.Path != "nested/hello.txt" || wr.BytesWritten != int64(len(payload)) {
			t.Fatalf("unexpected write resp: status=%d %+v", resp.StatusCode, wr)
		}
	}

	// 3. GET /v1/files/read supports offset & limit + X-File-Size header.
	{
		resp, err := http.Get(srv.URL + "/v1/files/read?path=nested/hello.txt&offset=4&limit=6")
		if err != nil {
			t.Fatalf("GET read: %v", err)
		}
		b, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK || string(b) != "456789" || resp.Header.Get("X-File-Size") != "16" {
			t.Fatalf("unexpected read: status=%d size=%q body=%q", resp.StatusCode, resp.Header.Get("X-File-Size"), b)
		}
	}

	// 4. GET /v1/files/download sets RFC Content-Disposition and Content-Length.
	{
		resp, err := http.Get(srv.URL + "/v1/files/download?path=nested/hello.txt")
		if err != nil {
			t.Fatalf("GET download: %v", err)
		}
		b, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK || string(b) != payload {
			t.Fatalf("unexpected download: status=%d body=%q", resp.StatusCode, b)
		}
		disp, params, err := mime.ParseMediaType(resp.Header.Get("Content-Disposition"))
		if err != nil || disp != "attachment" || params["filename"] != "hello.txt" {
			t.Fatalf("unexpected Content-Disposition %q: disp=%q params=%v err=%v", resp.Header.Get("Content-Disposition"), disp, params, err)
		}
		if cl := resp.Header.Get("Content-Length"); cl != "16" {
			t.Fatalf("unexpected Content-Length: %q", cl)
		}
	}

	// 5. Atomic overwrite of existing file leaves new contents and zero .voltagent-tmp-* remnants.
	{
		updated := "overwritten-contents"
		req, _ := http.NewRequest(http.MethodPut, srv.URL+"/v1/files/write?path=nested/hello.txt", strings.NewReader(updated))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("PUT overwrite: %v", err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("overwrite status=%d", resp.StatusCode)
		}

		readResp, err := http.Get(srv.URL + "/v1/files/read?path=nested/hello.txt")
		if err != nil {
			t.Fatalf("GET after overwrite: %v", err)
		}
		got, _ := io.ReadAll(readResp.Body)
		_ = readResp.Body.Close()
		if string(got) != updated {
			t.Fatalf("got %q after overwrite, want %q", got, updated)
		}

		entries, err := os.ReadDir(filepath.Join(root, "nested"))
		if err != nil {
			t.Fatalf("ReadDir nested: %v", err)
		}
		for _, e := range entries {
			if strings.HasPrefix(e.Name(), ".voltagent-tmp-") {
				t.Fatalf("found leftover temp file %q after atomic overwrite", e.Name())
			}
		}
	}

	// 6. POST /v1/files/upload multipart (default filename + legitimate "report..v2.txt") and raw body,
	//    verifying exact persisted bytes via GET /v1/files/read.
	{
		body, ct := makeMultipartBody(t, "file", "uploaded.bin", "multipart-payload")
		resp, err := http.Post(srv.URL+"/v1/files/upload", ct, body)
		if err != nil {
			t.Fatalf("POST multipart upload: %v", err)
		}
		var wr files.WriteResponse
		if err := json.NewDecoder(resp.Body).Decode(&wr); err != nil {
			t.Fatalf("decode upload resp: %v", err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusCreated || wr.Path != "uploaded.bin" || wr.BytesWritten != 17 {
			t.Fatalf("unexpected multipart upload resp: status=%d %+v", resp.StatusCode, wr)
		}
		// Read back uploaded.bin.
		r1, err := http.Get(srv.URL + "/v1/files/read?path=uploaded.bin")
		if err != nil {
			t.Fatalf("read back uploaded.bin: %v", err)
		}
		b1, _ := io.ReadAll(r1.Body)
		_ = r1.Body.Close()
		if r1.StatusCode != http.StatusOK || string(b1) != "multipart-payload" {
			t.Fatalf("uploaded.bin readback mismatch: status=%d body=%q", r1.StatusCode, b1)
		}

		// Legitimate filename containing ".." ("report..v2.txt") must succeed.
		bodyDots, ctDots := makeMultipartBody(t, "file", "report..v2.txt", "double-dot-ok")
		respDots, err := http.Post(srv.URL+"/v1/files/upload", ctDots, bodyDots)
		if err != nil {
			t.Fatalf("POST report..v2.txt: %v", err)
		}
		var wrDots files.WriteResponse
		_ = json.NewDecoder(respDots.Body).Decode(&wrDots)
		_ = respDots.Body.Close()
		if respDots.StatusCode != http.StatusCreated || wrDots.Path != "report..v2.txt" {
			t.Fatalf("expected report..v2.txt upload to succeed, got status=%d %+v", respDots.StatusCode, wrDots)
		}
		rDots, _ := http.Get(srv.URL + "/v1/files/read?path=report..v2.txt")
		bDots, _ := io.ReadAll(rDots.Body)
		_ = rDots.Body.Close()
		if string(bDots) != "double-dot-ok" {
			t.Fatalf("report..v2.txt readback=%q", bDots)
		}

		// Raw upload to explicit path + readback verification.
		resp2, err := http.Post(srv.URL+"/v1/files/upload?path=raw/item.dat&mkdir=true", "application/octet-stream", strings.NewReader("raw-bytes"))
		if err != nil {
			t.Fatalf("POST raw upload: %v", err)
		}
		var wr2 files.WriteResponse
		_ = json.NewDecoder(resp2.Body).Decode(&wr2)
		_ = resp2.Body.Close()
		if resp2.StatusCode != http.StatusCreated || wr2.Path != "raw/item.dat" || wr2.BytesWritten != 9 {
			t.Fatalf("unexpected raw upload resp: status=%d %+v", resp2.StatusCode, wr2)
		}
		r2, err := http.Get(srv.URL + "/v1/files/read?path=raw/item.dat")
		if err != nil {
			t.Fatalf("read back raw/item.dat: %v", err)
		}
		b2, _ := io.ReadAll(r2.Body)
		_ = r2.Body.Close()
		if r2.StatusCode != http.StatusOK || string(b2) != "raw-bytes" {
			t.Fatalf("raw/item.dat readback mismatch: status=%d body=%q", r2.StatusCode, b2)
		}
	}

	// 7. GET /v1/files/list normalizes "", ".", "/" to "." and lists nested subdir cleanly.
	for _, p := range []string{"", ".", "/", "///"} {
		resp, err := http.Get(srv.URL + "/v1/files/list?path=" + url.QueryEscape(p))
		if err != nil {
			t.Fatalf("GET list %q: %v", p, err)
		}
		var lr files.ListResponse
		if err := json.NewDecoder(resp.Body).Decode(&lr); err != nil {
			t.Fatalf("decode list: %v", err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK || lr.Path != "." || len(lr.Entries) != 4 {
			t.Fatalf("list(%q) unexpected: status=%d %+v", p, resp.StatusCode, lr)
		}
		if lr.Entries[0].Name != "nested" || !lr.Entries[0].IsDir ||
			lr.Entries[1].Name != "raw" ||
			lr.Entries[2].Name != "report..v2.txt" ||
			lr.Entries[3].Name != "uploaded.bin" {
			t.Fatalf("entries not sorted cleanly: %+v", lr.Entries)
		}
	}
	// List nested subdirectory.
	{
		resp, err := http.Get(srv.URL + "/v1/files/list?path=nested")
		if err != nil {
			t.Fatalf("GET list nested: %v", err)
		}
		var lr files.ListResponse
		_ = json.NewDecoder(resp.Body).Decode(&lr)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK || lr.Path != "nested" || len(lr.Entries) != 1 || lr.Entries[0].Path != "nested/hello.txt" {
			t.Fatalf("list(nested) unexpected: status=%d %+v", resp.StatusCode, lr)
		}
	}

	// 8. Negative validation cases: read dir, write dir, list file, missing multipart file part, invalid offset/limit.
	negCases := []struct {
		name       string
		method     string
		url        string
		body       io.Reader
		ct         string
		wantStatus int
		wantCode   string
	}{
		{"read_dir", http.MethodGet, srv.URL + "/v1/files/read?path=nested", nil, "", http.StatusBadRequest, "is_directory"},
		{"write_dir", http.MethodPut, srv.URL + "/v1/files/write?path=nested", strings.NewReader("x"), "", http.StatusBadRequest, "is_directory"},
		{"list_file", http.MethodGet, srv.URL + "/v1/files/list?path=nested/hello.txt", nil, "", http.StatusBadRequest, "not_a_directory"},
		{"invalid_offset_neg", http.MethodGet, srv.URL + "/v1/files/read?path=nested/hello.txt&offset=-1", nil, "", http.StatusBadRequest, "invalid_param"},
		{"invalid_offset_nan", http.MethodGet, srv.URL + "/v1/files/read?path=nested/hello.txt&offset=abc", nil, "", http.StatusBadRequest, "invalid_param"},
		{"invalid_limit_neg", http.MethodGet, srv.URL + "/v1/files/read?path=nested/hello.txt&limit=-5", nil, "", http.StatusBadRequest, "invalid_param"},
		{"invalid_limit_nan", http.MethodGet, srv.URL + "/v1/files/read?path=nested/hello.txt&limit=xyz", nil, "", http.StatusBadRequest, "invalid_param"},
	}
	for _, tc := range negCases {
		t.Run(tc.name, func(t *testing.T) {
			req, _ := http.NewRequest(tc.method, tc.url, tc.body)
			if tc.ct != "" {
				req.Header.Set("Content-Type", tc.ct)
			}
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatalf("request failed: %v", err)
			}
			var errBody map[string]string
			_ = json.NewDecoder(resp.Body).Decode(&errBody)
			_ = resp.Body.Close()
			if resp.StatusCode != tc.wantStatus || errBody["error"] != tc.wantCode {
				t.Fatalf("got status=%d code=%q want %d %q", resp.StatusCode, errBody["error"], tc.wantStatus, tc.wantCode)
			}
		})
	}
	// Multipart missing 'file' form part -> 400 missing_file_part.
	{
		body, ct := makeMultipartBody(t, "other_field", "ignored.txt", "data")
		resp, err := http.Post(srv.URL+"/v1/files/upload", ct, body)
		if err != nil {
			t.Fatalf("POST missing file part: %v", err)
		}
		var errBody map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusBadRequest || errBody["error"] != "missing_file_part" {
			t.Fatalf("expected 400 missing_file_part, got status=%d body=%v", resp.StatusCode, errBody)
		}
	}
}

func TestFilesPathEscapeSymlinkDefenseAndReadOnlyMode(t *testing.T) {
	outside := t.TempDir()
	secretFile := filepath.Join(outside, "secret.txt")
	if err := os.WriteFile(secretFile, []byte("TOP-SECRET"), 0o600); err != nil {
		t.Fatalf("write secret file: %v", err)
	}

	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "visible.txt"), []byte("ok"), 0o644); err != nil {
		t.Fatalf("write visible file: %v", err)
	}
	if err := os.Symlink(secretFile, filepath.Join(root, "escape_file")); err != nil {
		t.Fatalf("symlink file: %v", err)
	}
	if err := os.Symlink(outside, filepath.Join(root, "escape_dir")); err != nil {
		t.Fatalf("symlink dir: %v", err)
	}

	srvRW := newTestFilesServer(t, root, files.ModeReadWrite)

	// Lexical traversal, /.., absolute paths, NUL byte, symlink escapes across read/list/download/write/upload.
	escapeCases := []struct {
		name       string
		method     string
		endpoint   string
		queryExtra string
		rawPath    string
		wantStatus int
		wantCode   string
	}{
		{"dotdot_read", http.MethodGet, "/v1/files/read", "", "../secret.txt", http.StatusForbidden, "path_escape"},
		{"slash_dotdot_read", http.MethodGet, "/v1/files/read", "", "/..", http.StatusForbidden, "path_escape"},
		{"slash_dotdot_list", http.MethodGet, "/v1/files/list", "", "/../../..", http.StatusForbidden, "path_escape"},
		{"nested_dotdot_list", http.MethodGet, "/v1/files/list", "", "a/../../etc", http.StatusForbidden, "path_escape"},
		{"abs_path_read", http.MethodGet, "/v1/files/read", "", "/etc/passwd", http.StatusForbidden, "path_escape"},
		{"nul_byte_read", http.MethodGet, "/v1/files/read", "", "visible\x00.txt", http.StatusBadRequest, "invalid_path"},
		{"symlink_file_read", http.MethodGet, "/v1/files/read", "", "escape_file", http.StatusForbidden, "path_escape"},
		{"symlink_file_download", http.MethodGet, "/v1/files/download", "", "escape_file", http.StatusForbidden, "path_escape"},
		{"symlink_dir_list", http.MethodGet, "/v1/files/list", "", "escape_dir", http.StatusForbidden, "path_escape"},
		{"symlink_dir_read", http.MethodGet, "/v1/files/read", "", "escape_dir/secret.txt", http.StatusForbidden, "path_escape"},
		{"symlink_dir_write", http.MethodPut, "/v1/files/write", "", "escape_dir/pwned.txt", http.StatusForbidden, "path_escape"},
		{"symlink_dir_write_mkdir", http.MethodPut, "/v1/files/write", "&mkdir=true", "escape_dir/sub/pwned.txt", http.StatusForbidden, "path_escape"},
		{"symlink_file_write", http.MethodPut, "/v1/files/write", "", "escape_file", http.StatusForbidden, "path_escape"},
		{"raw_upload_dotdot", http.MethodPost, "/v1/files/upload", "", "../pwned.txt", http.StatusForbidden, "path_escape"},
		{"raw_upload_slash_dotdot", http.MethodPost, "/v1/files/upload", "", "/..", http.StatusForbidden, "path_escape"},
		{"raw_upload_symlink_dir", http.MethodPost, "/v1/files/upload", "&mkdir=true", "escape_dir/sub/pwned.txt", http.StatusForbidden, "path_escape"},
		{"raw_upload_symlink_file", http.MethodPost, "/v1/files/upload", "", "escape_file", http.StatusForbidden, "path_escape"},
	}

	for _, tc := range escapeCases {
		t.Run(tc.name, func(t *testing.T) {
			var body io.Reader
			if tc.method == http.MethodPut || tc.method == http.MethodPost {
				body = strings.NewReader("overwrite-attempt")
			}
			req, _ := http.NewRequest(tc.method, srvRW.URL+tc.endpoint+"?path="+url.QueryEscape(tc.rawPath)+tc.queryExtra, body)
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatalf("request failed: %v", err)
			}
			var errBody map[string]string
			_ = json.NewDecoder(resp.Body).Decode(&errBody)
			_ = resp.Body.Close()
			if resp.StatusCode != tc.wantStatus || errBody["error"] != tc.wantCode {
				t.Fatalf("got status=%d code=%q, want %d %q", resp.StatusCode, errBody["error"], tc.wantStatus, tc.wantCode)
			}
		})
	}

	// Multipart upload escape & filename sanitization cases.
	multipartCases := []struct {
		name       string
		query      string
		fileName   string
		wantStatus int
		wantCode   string
	}{
		{"mp_filename_dotdot_path", "", "../../evil.txt", http.StatusForbidden, "path_escape"},
		{"mp_filename_dotdot", "", "..", http.StatusForbidden, "path_escape"},
		{"mp_filename_slash", "", "sub/evil.txt", http.StatusBadRequest, "invalid_path"},
		{"mp_filename_backslash", "", `sub\evil.txt`, http.StatusBadRequest, "invalid_path"},
		{"mp_filename_dot", "", ".", http.StatusBadRequest, "invalid_path"},
		{"mp_filename_nul_raw", "", "bad\x00.txt", http.StatusBadRequest, "invalid_multipart"},
		{"mp_query_dotdot", "?path=../evil.txt", "safe.txt", http.StatusForbidden, "path_escape"},
		{"mp_query_slash_dotdot", "?path=/..", "safe.txt", http.StatusForbidden, "path_escape"},
		{"mp_query_symlink_dir", "?path=escape_dir/pwned.txt", "safe.txt", http.StatusForbidden, "path_escape"},
		{"mp_query_symlink_file", "?path=escape_file", "safe.txt", http.StatusForbidden, "path_escape"},
	}
	for _, tc := range multipartCases {
		t.Run(tc.name, func(t *testing.T) {
			body, ct := makeMultipartBody(t, "file", tc.fileName, "evil")
			resp, err := http.Post(srvRW.URL+"/v1/files/upload"+tc.query, ct, body)
			if err != nil {
				t.Fatalf("POST multipart %s: %v", tc.name, err)
			}
			var errBody map[string]string
			_ = json.NewDecoder(resp.Body).Decode(&errBody)
			_ = resp.Body.Close()
			if resp.StatusCode != tc.wantStatus || errBody["error"] != tc.wantCode {
				t.Fatalf("got status=%d code=%q, want %d %q", resp.StatusCode, errBody["error"], tc.wantStatus, tc.wantCode)
			}
		})
	}

	// RFC 5987 percent-encoded NUL byte in filename* reaches sanitizeUploadFilename -> 400 invalid_path.
	t.Run("mp_filename_nul_rfc5987", func(t *testing.T) {
		var body bytes.Buffer
		mw := multipart.NewWriter(&body)
		h := make(textproto.MIMEHeader)
		h.Set("Content-Disposition", `form-data; name="file"; filename*=UTF-8''bad%00.txt`)
		pw, err := mw.CreatePart(h)
		if err != nil {
			t.Fatalf("CreatePart: %v", err)
		}
		_, _ = pw.Write([]byte("evil"))
		_ = mw.Close()

		resp, err := http.Post(srvRW.URL+"/v1/files/upload", mw.FormDataContentType(), &body)
		if err != nil {
			t.Fatalf("POST multipart rfc5987 nul: %v", err)
		}
		var errBody map[string]string
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusBadRequest || errBody["error"] != "invalid_path" {
			t.Fatalf("got status=%d code=%q, want 400 invalid_path", resp.StatusCode, errBody["error"])
		}
	})

	// Ensure outside secret file was never touched and no pwned file created.
	gotSecret, err := os.ReadFile(secretFile)
	if err != nil || string(gotSecret) != "TOP-SECRET" {
		t.Fatalf("outside secret file modified! err=%v content=%q", err, gotSecret)
	}
	if _, err := os.Stat(filepath.Join(outside, "pwned.txt")); !os.IsNotExist(err) {
		t.Fatalf("file created outside root!")
	}
	if _, err := os.Stat(filepath.Join(outside, "sub")); !os.IsNotExist(err) {
		t.Fatalf("directory created outside root via mkdir=true!")
	}

	// Read-only mode enforcement: read/list/download succeed, write/upload fail closed with 403 read_only.
	srvRO := newTestFilesServer(t, root, files.ModeReadOnly)

	readResp, err := http.Get(srvRO.URL + "/v1/files/read?path=visible.txt")
	if err != nil {
		t.Fatalf("RO read: %v", err)
	}
	b, _ := io.ReadAll(readResp.Body)
	_ = readResp.Body.Close()
	if readResp.StatusCode != http.StatusOK || string(b) != "ok" {
		t.Fatalf("RO read unexpected: status=%d body=%q", readResp.StatusCode, b)
	}

	writeReq, _ := http.NewRequest(http.MethodPut, srvRO.URL+"/v1/files/write?path=blocked.txt", strings.NewReader("nope"))
	writeResp, err := http.DefaultClient.Do(writeReq)
	if err != nil {
		t.Fatalf("RO write: %v", err)
	}
	var roErr map[string]string
	_ = json.NewDecoder(writeResp.Body).Decode(&roErr)
	_ = writeResp.Body.Close()
	if writeResp.StatusCode != http.StatusForbidden || roErr["error"] != "read_only" {
		t.Fatalf("RO write expected 403 read_only, got status=%d body=%v", writeResp.StatusCode, roErr)
	}

	uploadResp, err := http.Post(srvRO.URL+"/v1/files/upload?path=blocked.txt", "application/octet-stream", strings.NewReader("nope"))
	if err != nil {
		t.Fatalf("RO upload: %v", err)
	}
	var roUploadErr map[string]string
	_ = json.NewDecoder(uploadResp.Body).Decode(&roUploadErr)
	_ = uploadResp.Body.Close()
	if uploadResp.StatusCode != http.StatusForbidden || roUploadErr["error"] != "read_only" {
		t.Fatalf("RO upload expected 403 read_only, got status=%d body=%v", uploadResp.StatusCode, roUploadErr)
	}
}
