package cache

import (
	"fyne.io/fyne/v2"
	"fyne.io/fyne/v2/internal/async"
)

var canvases async.Map[fyne.CanvasObject, *canvasInfo]

// GetCanvasForObject returns the canvas for the specified object.
func GetCanvasForObject(obj fyne.CanvasObject) fyne.Canvas {
	cinfo, ok := canvases.Load(obj)
	if cinfo == nil || !ok {
		return nil
	}
	cinfo.setAlive()
	return cinfo.canvas
}

// SetCanvasForObject sets the canvas for the specified object.
// The passed function will be called if the item was not previously attached to this canvas
func SetCanvasForObject(obj fyne.CanvasObject, c fyne.Canvas, setup func()) {
	// Evonet patch: refresh TTL on existing entries (and overwrite when moving
	// to a different canvas) so repaints keep visible widgets from being evicted
	// by cache.Clean(true).
	if old, found := canvases.Load(obj); found && old != nil && old.canvas == c {
		old.setAlive()
		return
	}

	cinfo := &canvasInfo{canvas: c}
	cinfo.setAlive()
	canvases.Store(obj, cinfo)

	if setup != nil {
		setup()
	}
}

type canvasInfo struct {
	expiringCache
	canvas fyne.Canvas
}
