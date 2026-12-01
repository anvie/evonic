package cache

import (
	"testing"

	"github.com/stretchr/testify/assert"
)

func TestSetCanvasForObject(t *testing.T) {
	c := &dummyCanvas{}
	obj := &dummyWidget{}

	called := 0
	setup := func() {
		called++
	}

	SetCanvasForObject(obj, c, setup)
	assert.Equal(t, 1, called)
	SetCanvasForObject(obj, c, setup)
	assert.Equal(t, 1, called)

	// a different canvas (object moved window)
	c2 := &dummyCanvas{}
	SetCanvasForObject(obj, c2, setup)
	assert.Equal(t, 2, called)
	assert.Equal(t, c2, GetCanvasForObject(obj))

	// subsequent calls on the new canvas should not re-run setup
	SetCanvasForObject(obj, c2, setup)
	assert.Equal(t, 2, called)
}

func TestSetCanvasForObjectRefreshesTTL(t *testing.T) {
	testClearAll()
	defer testClearAll()

	tm := &timeMock{}
	tm.setTime(10, 0)
	lastClean = tm.now

	c := &dummyCanvas{}
	obj := &dummyWidget{}
	SetCanvasForObject(obj, c, nil)

	// Simulate an idle period longer than ValidDuration followed by a repaint
	// (EnsureMinSize -> SetCanvasForObject) and cache.Clean(true).
	tm.setTime(11, 30)
	SetCanvasForObject(obj, c, nil)
	Clean(true)

	assert.Equal(t, c, GetCanvasForObject(obj))

	// Without further refreshes, the entry should still expire normally.
	tm.setTime(12, 45)
	Clean(true)
	assert.Nil(t, GetCanvasForObject(obj))
}
