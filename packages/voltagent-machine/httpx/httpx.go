package httpx

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"sync"
)

// Error pairs an HTTP status code with the standard VoltAgent JSON error
// envelope ({"error":"<code>","message":"<detail>"}).
type Error struct {
	Status  int    `json:"-"`
	Code    string `json:"error"`
	Message string `json:"message"`
}

// NewError constructs an *Error carrying HTTP status, machine-readable code,
// and human-readable detail message.
func NewError(status int, code, message string) *Error {
	return &Error{
		Status:  status,
		Code:    code,
		Message: message,
	}
}

// Error implements the error interface.
func (e *Error) Error() string {
	return e.Message
}

// WriteJSON encodes v as JSON with Content-Type: application/json and the given
// HTTP status code.
func WriteJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

// WriteError writes a standard JSON error envelope with status, code, and message.
func WriteError(w http.ResponseWriter, status int, code, message string) {
	WriteJSON(w, status, Error{
		Code:    code,
		Message: message,
	})
}

// WriteHTTPError writes err as a JSON error response. If err wraps an *Error,
// its Status, Code, and Message are used; otherwise 500 internal_error is sent.
func WriteHTTPError(w http.ResponseWriter, err error) {
	var httpErr *Error
	if errors.As(err, &httpErr) {
		WriteError(w, httpErr.Status, httpErr.Code, httpErr.Message)
		return
	}
	WriteError(w, http.StatusInternalServerError, "internal_error", err.Error())
}

// RandomHex reads numBytes from crypto/rand and returns a lowercase hex string
// of length 2*numBytes.
func RandomHex(numBytes int) (string, error) {
	buf := make([]byte, numBytes)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return hex.EncodeToString(buf), nil
}

// OnceCloseListener wraps a net.Listener so Close can be invoked safely and
// idempotently from both explicit listener teardown (StopAccepting / rollback)
// and http.Server.Shutdown without double-closing the underlying descriptor.
type OnceCloseListener struct {
	net.Listener
	once     sync.Once
	closeErr error
}

// NewOnceCloseListener wraps ln with an idempotent Close guard.
func NewOnceCloseListener(ln net.Listener) *OnceCloseListener {
	return &OnceCloseListener{Listener: ln}
}

// Close closes the underlying net.Listener at most once and returns its result.
func (l *OnceCloseListener) Close() error {
	l.once.Do(func() {
		l.closeErr = l.Listener.Close()
	})
	return l.closeErr
}
