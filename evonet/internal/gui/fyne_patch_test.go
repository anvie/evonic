package gui

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// TestVendoredFyneKeepsRichTextRefreshPatch guards the local Fyne patch that
// fixed the macOS GUI freeze (see docs/vendored-fyne.md).
//
// The GUI packages are only compiled for darwin/windows, and the vendored Fyne
// tree is a partial copy, so CI on Linux cannot compile or run the patched
// renderer. This test reads the source instead: it fails if a future Fyne bump
// silently restores the per-row []rune conversion, which made a 1,000-line log
// refresh quadratic (168 ms / 250 MiB per refresh) and froze the window.
func TestVendoredFyneKeepsRichTextRefreshPatch(t *testing.T) {
	path := filepath.Join("..", "..", "third_party", "fyne", "widget", "richtext.go")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read vendored richtext.go: %v", err)
	}

	body, ok := functionBody(string(raw), "func (r *textRenderer) Refresh() {")
	if !ok {
		t.Fatalf("%s does not contain textRenderer.Refresh", path)
	}

	if strings.Contains(body, "[]rune(textSeg.Text)") {
		t.Error("textRenderer.Refresh converts segment text to []rune inside the row loop; " +
			"that is the quadratic path that froze the macOS GUI (see docs/vendored-fyne.md)")
	}
	if !strings.Contains(body, "runesFor(") {
		t.Error("textRenderer.Refresh no longer uses the per-segment rune cache; " +
			"the Evonet patch was probably lost while updating Fyne (see docs/vendored-fyne.md)")
	}
}

// TestVendoredFyneKeepsSetCanvasTTLRefreshPatch guards the local Fyne patch in
// cache.SetCanvasForObject that prevents visible widgets (such as the server
// dropdown) from being evicted from the canvas cache after >60s idle + repaint.
func TestVendoredFyneKeepsSetCanvasTTLRefreshPatch(t *testing.T) {
	path := filepath.Join("..", "..", "third_party", "fyne", "internal", "cache", "canvases.go")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read vendored canvases.go: %v", err)
	}

	body, ok := functionBody(string(raw), "func SetCanvasForObject(obj fyne.CanvasObject, c fyne.Canvas, setup func()) {")
	if !ok {
		t.Fatalf("%s does not contain SetCanvasForObject", path)
	}

	if strings.Contains(body, "LoadOrStore(") {
		t.Error("SetCanvasForObject uses LoadOrStore without refreshing TTL on existing entries; " +
			"that caused widgets to expire and crash on click after idle (see docs/vendored-fyne.md)")
	}
	if !strings.Contains(body, "old.setAlive()") || !strings.Contains(body, "canvases.Store(") {
		t.Error("SetCanvasForObject is missing the TTL refresh / Store patch " +
			"(see docs/vendored-fyne.md)")
	}
}

// TestVendoredFyneKeepsSelectShowPopUpNilGuard guards the defensive nil-canvas
// check in Select.showPopUp so a nil canvas cannot crash the GUI.
func TestVendoredFyneKeepsSelectShowPopUpNilGuard(t *testing.T) {
	path := filepath.Join("..", "..", "third_party", "fyne", "widget", "select.go")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read vendored select.go: %v", err)
	}

	body, ok := functionBody(string(raw), "func (s *Select) showPopUp() {")
	if !ok {
		t.Fatalf("%s does not contain Select.showPopUp", path)
	}

	nilCheck := strings.Index(body, "if c == nil")
	popupCall := strings.Index(body, "NewPopUpMenu(")
	if nilCheck < 0 || popupCall < 0 || nilCheck > popupCall {
		t.Error("Select.showPopUp must guard against c == nil before calling NewPopUpMenu " +
			"(see docs/vendored-fyne.md)")
	}
}

// functionBody returns the body of the top-level function whose declaration is
// exactly decl, up to the start of the next top-level declaration.
func functionBody(src, decl string) (string, bool) {
	start := strings.Index(src, decl)
	if start < 0 {
		return "", false
	}
	rest := src[start+len(decl):]
	end := strings.Index(rest, "\nfunc ")
	if end < 0 {
		end = len(rest)
	}
	return rest[:end], true
}
