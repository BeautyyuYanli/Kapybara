package files

import (
	"errors"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"os"
	"path"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/BeautyyuYanli/Kapybara/packages/kaly-machine/httpx"
)

const (
	// ModeReadWrite allows listing, reading, downloading, writing, and uploading.
	ModeReadWrite = "rw"
	// ModeReadOnly restricts endpoints to listing, reading, and downloading.
	ModeReadOnly = "ro"
)

// Config configures the Direct Machine /v1/files/* handler.
type Config struct {
	// RootDir is the filesystem directory bounding all file operations via os.Root.
	RootDir string
	// Mode must be "rw" or "ro".
	Mode string
}

// Entry represents one directory entry returned by GET /v1/files/list.
type Entry struct {
	Name    string `json:"name"`
	Path    string `json:"path"`
	IsDir   bool   `json:"is_dir"`
	Size    int64  `json:"size"`
	Mode    string `json:"mode"`
	ModTime string `json:"mod_time"`
}

// ListResponse is returned by GET /v1/files/list.
type ListResponse struct {
	Path    string  `json:"path"`
	Entries []Entry `json:"entries"`
}

// WriteResponse is returned by PUT /v1/files/write and POST /v1/files/upload.
type WriteResponse struct {
	Path         string `json:"path"`
	BytesWritten int64  `json:"bytes_written"`
}

// Handler serves /v1/files/* strictly inside an opened os.Root.
// All handler methods are safe for concurrent HTTP requests. Call Close during
// daemon shutdown to release the underlying root directory descriptor.
type Handler struct {
	root *os.Root
	mode string
}

// NewHandler validates cfg and opens cfg.RootDir with os.OpenRoot.
func NewHandler(cfg Config) (*Handler, error) {
	if cfg.RootDir == "" {
		return nil, errors.New("files: RootDir is required")
	}
	if cfg.Mode != ModeReadWrite && cfg.Mode != ModeReadOnly {
		return nil, fmt.Errorf("files: invalid mode %q (must be %q or %q)", cfg.Mode, ModeReadWrite, ModeReadOnly)
	}
	root, err := os.OpenRoot(cfg.RootDir)
	if err != nil {
		return nil, fmt.Errorf("files: open root %q: %w", cfg.RootDir, err)
	}
	return &Handler{
		root: root,
		mode: cfg.Mode,
	}, nil
}

// Mode returns the configured file access mode ("rw" or "ro").
func (h *Handler) Mode() string {
	if h == nil {
		return ""
	}
	return h.mode
}

// Close releases the underlying os.Root file descriptor.
func (h *Handler) Close() error {
	if h == nil || h.root == nil {
		return nil
	}
	return h.root.Close()
}

// RegisterRoutes registers all five /v1/files/* endpoints on mux.
// Callers must guard mux with control-plane Bearer authentication middleware.
func (h *Handler) RegisterRoutes(mux *http.ServeMux) {
	mux.HandleFunc("GET /v1/files/list", h.handleList)
	mux.HandleFunc("GET /v1/files/read", h.handleRead)
	mux.HandleFunc("PUT /v1/files/write", h.handleWrite)
	mux.HandleFunc("POST /v1/files/upload", h.handleUpload)
	mux.HandleFunc("GET /v1/files/download", h.handleDownload)
}

func (h *Handler) handleList(w http.ResponseWriter, r *http.Request) {
	rel, err := normalizeRelPath(r.URL.Query().Get("path"))
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}

	f, err := h.root.Open(rel)
	if err != nil {
		httpx.WriteHTTPError(w, classifyFSError(err))
		return
	}
	defer func() { _ = f.Close() }()

	info, err := f.Stat()
	if err != nil {
		httpx.WriteHTTPError(w, classifyFSError(err))
		return
	}
	if !info.IsDir() {
		httpx.WriteError(w, http.StatusBadRequest, "not_a_directory", "requested path is not a directory")
		return
	}

	dirEntries, err := f.ReadDir(-1)
	if err != nil {
		httpx.WriteHTTPError(w, classifyFSError(err))
		return
	}
	slices.SortFunc(dirEntries, func(a, b os.DirEntry) int {
		return strings.Compare(a.Name(), b.Name())
	})

	entries := make([]Entry, 0, len(dirEntries))
	for _, de := range dirEntries {
		fi, err := de.Info()
		if err != nil {
			if errors.Is(err, os.ErrNotExist) {
				continue
			}
			httpx.WriteHTTPError(w, classifyFSError(err))
			return
		}
		entryPath := de.Name()
		if rel != "." {
			entryPath = path.Join(rel, de.Name())
		}
		entries = append(entries, Entry{
			Name:    de.Name(),
			Path:    entryPath,
			IsDir:   fi.IsDir(),
			Size:    fi.Size(),
			Mode:    fmt.Sprintf("%04o", fi.Mode().Perm()),
			ModTime: fi.ModTime().UTC().Format(time.RFC3339),
		})
	}

	httpx.WriteJSON(w, http.StatusOK, ListResponse{
		Path:    rel,
		Entries: entries,
	})
}

func (h *Handler) handleRead(w http.ResponseWriter, r *http.Request) {
	rel, err := normalizeRelPath(r.URL.Query().Get("path"))
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}

	q := r.URL.Query()
	var offset int64
	if rawOffset := q.Get("offset"); rawOffset != "" {
		v, err := strconv.ParseInt(rawOffset, 10, 64)
		if err != nil || v < 0 {
			httpx.WriteError(w, http.StatusBadRequest, "invalid_param", "offset must be a non-negative integer")
			return
		}
		offset = v
	}
	var limit int64
	hasLimit := false
	if rawLimit := q.Get("limit"); rawLimit != "" {
		v, err := strconv.ParseInt(rawLimit, 10, 64)
		if err != nil || v < 0 {
			httpx.WriteError(w, http.StatusBadRequest, "invalid_param", "limit must be a non-negative integer")
			return
		}
		limit = v
		hasLimit = true
	}

	f, info, err := h.openRegularFile(rel)
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}
	defer func() { _ = f.Close() }()

	if offset > 0 {
		if _, err := f.Seek(offset, io.SeekStart); err != nil {
			httpx.WriteHTTPError(w, classifyFSError(err))
			return
		}
	}

	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("X-File-Size", strconv.FormatInt(info.Size(), 10))
	w.WriteHeader(http.StatusOK)

	if hasLimit {
		_, _ = io.CopyN(w, f, limit)
	} else {
		_, _ = io.Copy(w, f)
	}
}

func (h *Handler) handleWrite(w http.ResponseWriter, r *http.Request) {
	if h.mode != ModeReadWrite {
		httpx.WriteError(w, http.StatusForbidden, "read_only", "files endpoint is configured read-only")
		return
	}

	q := r.URL.Query()
	rel, err := normalizeRelPath(q.Get("path"))
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}
	if rel == "." {
		httpx.WriteError(w, http.StatusBadRequest, "invalid_path", "file path is required")
		return
	}

	mkdir, err := parseBoolParam(q.Get("mkdir"))
	if err != nil {
		httpx.WriteError(w, http.StatusBadRequest, "invalid_param", "mkdir must be true or false")
		return
	}

	written, err := h.writeAtomic(rel, mkdir, r.Body)
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}

	httpx.WriteJSON(w, http.StatusOK, WriteResponse{
		Path:         rel,
		BytesWritten: written,
	})
}

func (h *Handler) handleUpload(w http.ResponseWriter, r *http.Request) {
	if h.mode != ModeReadWrite {
		httpx.WriteError(w, http.StatusForbidden, "read_only", "files endpoint is configured read-only")
		return
	}

	q := r.URL.Query()
	mkdir, err := parseBoolParam(q.Get("mkdir"))
	if err != nil {
		httpx.WriteError(w, http.StatusBadRequest, "invalid_param", "mkdir must be true or false")
		return
	}

	rawPath := q.Get("path")
	mediaType, _, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))

	if mediaType == "multipart/form-data" {
		mr, err := r.MultipartReader()
		if err != nil {
			httpx.WriteError(w, http.StatusBadRequest, "invalid_multipart", fmt.Sprintf("invalid multipart body: %v", err))
			return
		}
		for {
			part, err := mr.NextPart()
			if errors.Is(err, io.EOF) {
				httpx.WriteError(w, http.StatusBadRequest, "missing_file_part", "multipart request must include a 'file' form part")
				return
			}
			if err != nil {
				httpx.WriteError(w, http.StatusBadRequest, "invalid_multipart", fmt.Sprintf("read multipart part: %v", err))
				return
			}
			if part.FormName() != "file" {
				_ = part.Close()
				continue
			}

			var rel string
			if rawPath != "" {
				rel, err = normalizeRelPath(rawPath)
			} else {
				rel, err = sanitizeUploadFilename(rawPartFilename(part))
			}
			if err != nil {
				_ = part.Close()
				httpx.WriteHTTPError(w, err)
				return
			}
			if rel == "." {
				_ = part.Close()
				httpx.WriteError(w, http.StatusBadRequest, "invalid_path", "upload destination path is required")
				return
			}

			written, writeErr := h.writeAtomic(rel, mkdir, part)
			_ = part.Close()
			if writeErr != nil {
				httpx.WriteHTTPError(w, writeErr)
				return
			}
			httpx.WriteJSON(w, http.StatusCreated, WriteResponse{
				Path:         rel,
				BytesWritten: written,
			})
			return
		}
	}

	// Raw streaming upload fallback when Content-Type is not multipart/form-data.
	if rawPath == "" {
		httpx.WriteError(w, http.StatusBadRequest, "invalid_path", "path query parameter is required for non-multipart uploads")
		return
	}
	rel, err := normalizeRelPath(rawPath)
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}
	if rel == "." {
		httpx.WriteError(w, http.StatusBadRequest, "invalid_path", "file path is required")
		return
	}

	written, err := h.writeAtomic(rel, mkdir, r.Body)
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}

	httpx.WriteJSON(w, http.StatusCreated, WriteResponse{
		Path:         rel,
		BytesWritten: written,
	})
}

func (h *Handler) handleDownload(w http.ResponseWriter, r *http.Request) {
	rel, err := normalizeRelPath(r.URL.Query().Get("path"))
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}

	f, info, err := h.openRegularFile(rel)
	if err != nil {
		httpx.WriteHTTPError(w, err)
		return
	}
	defer func() { _ = f.Close() }()

	disposition := mime.FormatMediaType("attachment", map[string]string{"filename": path.Base(rel)})
	if disposition == "" {
		disposition = "attachment"
	}
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Disposition", disposition)
	w.Header().Set("Content-Length", strconv.FormatInt(info.Size(), 10))
	w.WriteHeader(http.StatusOK)

	_, _ = io.Copy(w, f)
}

func (h *Handler) openRegularFile(rel string) (*os.File, os.FileInfo, error) {
	if rel == "." {
		return nil, nil, httpx.NewError(http.StatusBadRequest, "is_directory", "path refers to a directory")
	}
	f, err := h.root.Open(rel)
	if err != nil {
		return nil, nil, classifyFSError(err)
	}
	info, err := f.Stat()
	if err != nil {
		_ = f.Close()
		return nil, nil, classifyFSError(err)
	}
	if info.IsDir() {
		_ = f.Close()
		return nil, nil, httpx.NewError(http.StatusBadRequest, "is_directory", "path is a directory")
	}
	return f, info, nil
}

// writeAtomic streams src into a temporary file created inside os.Root in the
// target's parent directory and atomically commits it via os.Root.Rename.
func (h *Handler) writeAtomic(rel string, mkdir bool, src io.Reader) (int64, error) {
	parent := path.Dir(rel)
	if parent != "." && mkdir {
		if err := h.root.MkdirAll(parent, 0o755); err != nil {
			return 0, classifyFSError(err)
		}
	}

	// Guard against writing onto an existing directory or an escaping leaf symlink.
	if fi, err := h.root.Lstat(rel); err == nil {
		if fi.IsDir() {
			return 0, httpx.NewError(http.StatusBadRequest, "is_directory", "destination path is a directory")
		}
		if fi.Mode()&os.ModeSymlink != 0 {
			if _, statErr := h.root.Stat(rel); statErr != nil && isPathEscapeErr(statErr) {
				return 0, httpx.NewError(http.StatusForbidden, "path_escape", "path escapes files root via symlink")
			}
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return 0, classifyFSError(err)
	}

	tmpName, tmpFile, err := h.createTempInRoot(parent)
	if err != nil {
		return 0, classifyFSError(err)
	}
	committed := false
	defer func() {
		if !committed {
			_ = h.root.Remove(tmpName)
		}
	}()

	written, copyErr := io.Copy(tmpFile, src)
	if copyErr != nil {
		_ = tmpFile.Close()
		return 0, httpx.NewError(http.StatusInternalServerError, "write_failed", fmt.Sprintf("stream body to temp file: %v", copyErr))
	}
	if err := tmpFile.Sync(); err != nil {
		_ = tmpFile.Close()
		return 0, classifyFSError(err)
	}
	if err := tmpFile.Close(); err != nil {
		return 0, classifyFSError(err)
	}

	if err := h.root.Rename(tmpName, rel); err != nil {
		return 0, classifyFSError(err)
	}
	committed = true
	return written, nil
}

func (h *Handler) createTempInRoot(parent string) (string, *os.File, error) {
	for range 8 {
		suffix, err := httpx.RandomHex(8)
		if err != nil {
			return "", nil, err
		}
		base := ".kaly-tmp-" + suffix
		tmpRel := base
		if parent != "." {
			tmpRel = path.Join(parent, base)
		}
		f, err := h.root.OpenFile(tmpRel, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
		if err != nil {
			if errors.Is(err, os.ErrExist) {
				continue
			}
			return "", nil, err
		}
		return tmpRel, f, nil
	}
	return "", nil, errors.New("could not allocate unique temp file name")
}

// normalizeRelPath validates and cleans a relative query path.
// Empty, ".", and pure-slash paths ("/", "///") normalize to ".".
// NUL bytes fail with 400 invalid_path; non-root absolute paths (including
// "/..", "/../../..", "/etc/passwd") and cleaned paths traversing above "."
// fail with 403 path_escape.
func normalizeRelPath(raw string) (string, error) {
	if strings.ContainsRune(raw, '\x00') {
		return "", httpx.NewError(http.StatusBadRequest, "invalid_path", "path contains NUL byte")
	}
	if raw == "" || raw == "." || strings.Trim(raw, "/") == "" {
		return ".", nil
	}
	if strings.HasPrefix(raw, "/") {
		return "", httpx.NewError(http.StatusForbidden, "path_escape", "absolute paths are not permitted")
	}
	cleaned := path.Clean(raw)
	if cleaned == ".." || strings.HasPrefix(cleaned, "../") {
		return "", httpx.NewError(http.StatusForbidden, "path_escape", "path escapes files root")
	}
	return cleaned, nil
}

// rawPartFilename extracts the raw filename parameter from the part's
// Content-Disposition header before multipart.Part.FileName() applies
// filepath.Base, allowing sanitizeUploadFilename to reject path-traversal
// attempts rather than silently flattening them into root.
func rawPartFilename(part *multipart.Part) string {
	_, params, err := mime.ParseMediaType(part.Header.Get("Content-Disposition"))
	if err == nil {
		if fn, ok := params["filename"]; ok {
			return fn
		}
	}
	return part.FileName()
}

// sanitizeUploadFilename validates a multipart part filename when ?path is
// omitted. Rejects empty names, NUL bytes, path separators ('/', '\'), ".",
// and "..", while permitting legitimate filenames containing ".." such as
// "report..v2.txt".
func sanitizeUploadFilename(name string) (string, error) {
	if name == "" || strings.ContainsRune(name, '\x00') {
		return "", httpx.NewError(http.StatusBadRequest, "invalid_path", "multipart file part has empty or invalid filename")
	}
	if name == ".." {
		return "", httpx.NewError(http.StatusForbidden, "path_escape", "multipart filename contains path traversal")
	}
	if strings.ContainsAny(name, `/\`) {
		if strings.Contains(name, "..") {
			return "", httpx.NewError(http.StatusForbidden, "path_escape", "multipart filename contains path traversal")
		}
		return "", httpx.NewError(http.StatusBadRequest, "invalid_path", "multipart filename must not contain path separators")
	}
	if name == "." {
		return "", httpx.NewError(http.StatusBadRequest, "invalid_path", "invalid multipart filename")
	}
	return name, nil
}

func parseBoolParam(raw string) (bool, error) {
	if raw == "" {
		return false, nil
	}
	return strconv.ParseBool(raw)
}

// isPathEscapeErr detects os.Root containment failures. Go's stdlib
// os.errPathEscapes ("path escapes from parent") is unexported in os/file.go,
// while Linux openat2(RESOLVE_BENEATH) can surface syscall.EXDEV directly.
func isPathEscapeErr(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, syscall.EXDEV) {
		return true
	}
	return strings.Contains(err.Error(), "path escapes from parent")
}

func classifyFSError(err error) *httpx.Error {
	switch {
	case isPathEscapeErr(err):
		return httpx.NewError(http.StatusForbidden, "path_escape", "path escapes files root")
	case errors.Is(err, os.ErrNotExist):
		return httpx.NewError(http.StatusNotFound, "not_found", "file or directory not found")
	case errors.Is(err, os.ErrPermission):
		return httpx.NewError(http.StatusForbidden, "permission_denied", "permission denied")
	case errors.Is(err, syscall.EISDIR):
		return httpx.NewError(http.StatusBadRequest, "is_directory", "path is a directory")
	case errors.Is(err, syscall.ENOTDIR):
		return httpx.NewError(http.StatusBadRequest, "not_a_directory", "path component is not a directory")
	case errors.Is(err, os.ErrInvalid):
		return httpx.NewError(http.StatusBadRequest, "invalid_path", "invalid path")
	default:
		return httpx.NewError(http.StatusInternalServerError, "io_error", err.Error())
	}
}
