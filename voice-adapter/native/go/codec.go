// Package main builds libz0codec_go: a JSON encoder that walks Python objects through the CPython C API.
// Output is byte-identical to json.dumps(obj, ensure_ascii=False, default=str). The JSON walking, escaping and
// buffering are Go; the C preamble is only thin accessors for CPython macros that cgo cannot call.
package main

/*
#include <Python.h>
#include <string.h>

typedef struct {
	int kind;
	long long ll;
	double d;
	const char *p;
	Py_ssize_t n;
	char buf[40];
} z0info;

enum { K_NONE, K_TRUE, K_FALSE, K_STR, K_INT, K_BIGINT, K_FLOAT, K_DICT, K_LIST, K_TUPLE, K_OTHER, K_STRFAIL };

static void z0_classify(PyObject **objs, z0info *out, Py_ssize_t cnt) {
	for (Py_ssize_t i = 0; i < cnt; i++) {
		PyObject *o = objs[i];
		z0info *r = &out[i];
		if (o == Py_None) r->kind = K_NONE;
		else if (o == Py_True) r->kind = K_TRUE;
		else if (o == Py_False) r->kind = K_FALSE;
		else if (PyUnicode_Check(o)) {
			r->p = PyUnicode_AsUTF8AndSize(o, &r->n);
			if (r->p) r->kind = K_STR; else { PyErr_Clear(); r->kind = K_STRFAIL; }
		} else if (PyLong_Check(o)) {
			int ov = 0;
			r->ll = PyLong_AsLongLongAndOverflow(o, &ov);
			r->kind = ov ? K_BIGINT : K_INT;
		} else if (PyFloat_Check(o)) {
			r->kind = K_FLOAT;
			r->d = PyFloat_AS_DOUBLE(o);
			r->n = 0;
			if (Py_IS_FINITE(r->d)) {
				char *s = PyOS_double_to_string(r->d, 'r', 0, Py_DTSF_ADD_DOT_0, NULL);
				if (s) { r->n = (Py_ssize_t)strlen(s); if (r->n < 40) memcpy(r->buf, s, r->n); else r->n = 0; PyMem_Free(s); }
			}
		} else if (PyDict_Check(o)) { r->kind = K_DICT; r->n = PyDict_GET_SIZE(o); }
		else if (PyList_Check(o)) { r->kind = K_LIST; r->n = PyList_GET_SIZE(o); }
		else if (PyTuple_Check(o)) { r->kind = K_TUPLE; r->n = PyTuple_GET_SIZE(o); }
		else r->kind = K_OTHER;
	}
}

// Fill buf with new references: dict -> k0,v0,k1,v1...; list/tuple -> items. Returns objects stored (<= cap).
// Items are classified in the same call. They stay borrowed while no child can run Python code (leaf containers);
// otherwise (a child container or default() object) they are INCREF'd (*owned = 1) and z0_release must follow.
static Py_ssize_t z0_fill(PyObject *o, int kind, PyObject **buf, z0info *out, Py_ssize_t cap, int *owned) {
	Py_ssize_t c = 0;
	if (kind == K_DICT) {
		Py_ssize_t pos = 0; PyObject *k, *v;
		while (c + 2 <= cap && PyDict_Next(o, &pos, &k, &v)) { buf[c++] = k; buf[c++] = v; }
	} else if (kind == K_LIST) {
		for (Py_ssize_t i = 0; i < cap && i < PyList_GET_SIZE(o); i++) buf[c++] = PyList_GET_ITEM(o, i);
	} else {
		for (Py_ssize_t i = 0; i < cap && i < PyTuple_GET_SIZE(o); i++) buf[c++] = PyTuple_GET_ITEM(o, i);
	}
	z0_classify(buf, out, c);
	*owned = 0;
	for (Py_ssize_t i = 0; i < c; i++) if (out[i].kind >= K_DICT && out[i].kind <= K_OTHER) { *owned = 1; break; }
	if (*owned) for (Py_ssize_t i = 0; i < c; i++) Py_INCREF(buf[i]);
	return c;
}
static void z0_release(PyObject **buf, Py_ssize_t cnt) { for (Py_ssize_t i = 0; i < cnt; i++) Py_DECREF(buf[i]); }
static void z0_decref(PyObject *o) { Py_DECREF(o); }

// Slow paths. All return NULL with a Python exception set on failure.
static PyObject *z0_int_repr(PyObject *o) { return PyLong_Type.tp_repr(o); }
static const char *z0_utf8(PyObject *o, Py_ssize_t *n) { return PyUnicode_AsUTF8AndSize(o, n); }
static PyObject *z0_surrogate_bytes(PyObject *o, const char **p, Py_ssize_t *n) {
	PyObject *b = PyUnicode_AsEncodedString(o, "utf-8", "surrogatepass");
	if (b && PyBytes_AsStringAndSize(b, (char **)p, n) < 0) { Py_DECREF(b); return NULL; }
	return b;
}
static PyObject *z0_call(PyObject *fn, PyObject *arg) { return PyObject_CallOneArg(fn, arg); }
static PyObject *z0_mkstr(const char *p, Py_ssize_t n, int surrogates) {
	return surrogates ? PyUnicode_DecodeUTF8(p, n, "surrogatepass") : PyUnicode_FromStringAndSize(p, n);
}
static PyObject *z0_mkbytes(const char *p, Py_ssize_t n) { return PyBytes_FromStringAndSize(p, n); }
static void z0_err(int which, const char *msg) {
	PyObject *t = which == 0 ? PyExc_TypeError : which == 1 ? PyExc_ValueError : which == 2 ? PyExc_RecursionError : PyExc_RuntimeError;
	PyErr_SetString(t, msg);
}
static void z0_key_err(PyObject *o) { PyErr_Format(PyExc_TypeError, "keys must be str, int, float, bool or None, not %.100s", Py_TYPE(o)->tp_name); }
*/
import "C"

import (
	"math"
	"runtime"
	"strconv"
	"sync"
	"unsafe"
)

const maxDepth = 1000

type enc struct {
	out   []byte
	objs  []*C.PyObject // scratch stack of owned references, segmented per container
	info  []C.z0info
	path  []uintptr // containers being encoded (cycle check)
	def   *C.PyObject
	line  bool
	owned C.int
	sur   bool // output holds surrogate bytes (WTF-8): decode with surrogatepass
}

var pool = sync.Pool{New: func() any { return &enc{out: make([]byte, 0, 4096)} }}

func (e *enc) fail(which C.int, msg string) bool {
	cs := C.CString(msg)
	C.z0_err(which, cs)
	C.free(unsafe.Pointer(cs))
	return false
}

func (e *enc) classify(base, cnt int) {
	if cnt == 0 {
		return
	}
	C.z0_classify(&e.objs[base], &e.info[base], C.Py_ssize_t(cnt))
}

// grow appends cnt scratch slots.
func (e *enc) grow(cnt int) {
	for i := 0; i < cnt; i++ {
		e.objs = append(e.objs, nil)
		e.info = append(e.info, C.z0info{})
	}
}

const hexd = "0123456789abcdef"

func (e *enc) str(p *C.char, n int) {
	s := unsafe.Slice((*byte)(unsafe.Pointer(p)), n)
	e.out = append(e.out, '"')
	start := 0
	for i := 0; i < len(s); i++ {
		c := s[i]
		if c >= 0x20 && c != '"' && c != '\\' {
			continue
		}
		e.out = append(e.out, s[start:i]...)
		start = i + 1
		switch c {
		case '"':
			e.out = append(e.out, '\\', '"')
		case '\\':
			e.out = append(e.out, '\\', '\\')
		case '\n':
			e.out = append(e.out, '\\', 'n')
		case '\r':
			e.out = append(e.out, '\\', 'r')
		case '\t':
			e.out = append(e.out, '\\', 't')
		case '\b':
			e.out = append(e.out, '\\', 'b')
		case '\f':
			e.out = append(e.out, '\\', 'f')
		default:
			e.out = append(e.out, '\\', 'u', '0', '0', hexd[c>>4], hexd[c&15])
		}
	}
	e.out = append(e.out, s[start:]...)
	e.out = append(e.out, '"')
}

// strFail handles a str with no UTF-8 view (lone surrogate).
func (e *enc) strFail(o *C.PyObject) bool {
	if e.line { // surface the UnicodeEncodeError (a ValueError), like the text file did
		var n C.Py_ssize_t
		C.z0_utf8(o, &n)
		return false
	}
	var p *C.char
	var n C.Py_ssize_t
	b := C.z0_surrogate_bytes(o, &p, &n)
	if b == nil {
		return false
	}
	e.sur = true
	e.str(p, int(n))
	C.z0_decref(b)
	return true
}

func (e *enc) float(r *C.z0info) {
	d := float64(r.d)
	switch {
	case math.IsNaN(d):
		e.out = append(e.out, "NaN"...)
	case math.IsInf(d, 1):
		e.out = append(e.out, "Infinity"...)
	case math.IsInf(d, -1):
		e.out = append(e.out, "-Infinity"...)
	default:
		e.out = append(e.out, unsafe.Slice((*byte)(unsafe.Pointer(&r.buf[0])), int(r.n))...)
	}
}

func (e *enc) bigInt(o *C.PyObject) bool {
	s := C.z0_int_repr(o)
	if s == nil {
		return false
	}
	var n C.Py_ssize_t
	p := C.z0_utf8(s, &n)
	if p == nil {
		C.z0_decref(s)
		return false
	}
	e.out = append(e.out, unsafe.Slice((*byte)(unsafe.Pointer(p)), int(n))...)
	C.z0_decref(s)
	return true
}

// key writes the dict key in scratch slot idx as a JSON string.
func (e *enc) key(idx int) bool {
	o, r := e.objs[idx], &e.info[idx]
	switch r.kind {
	case C.K_STR:
		e.str(r.p, int(r.n))
	case C.K_STRFAIL:
		return e.strFail(o)
	case C.K_NONE:
		e.out = append(e.out, `"null"`...)
	case C.K_TRUE:
		e.out = append(e.out, `"true"`...)
	case C.K_FALSE:
		e.out = append(e.out, `"false"`...)
	case C.K_INT:
		e.out = append(e.out, '"')
		e.out = strconv.AppendInt(e.out, int64(r.ll), 10)
		e.out = append(e.out, '"')
	case C.K_BIGINT:
		e.out = append(e.out, '"')
		if !e.bigInt(o) {
			return false
		}
		e.out = append(e.out, '"')
	case C.K_FLOAT:
		e.out = append(e.out, '"')
		e.float(r)
		e.out = append(e.out, '"')
	default:
		C.z0_key_err(o)
		return false
	}
	return true
}

// value encodes the object in scratch slot idx.
func (e *enc) value(idx, depth int) bool {
	o, r := e.objs[idx], &e.info[idx]
	switch r.kind {
	case C.K_NONE:
		e.out = append(e.out, "null"...)
	case C.K_TRUE:
		e.out = append(e.out, "true"...)
	case C.K_FALSE:
		e.out = append(e.out, "false"...)
	case C.K_STR:
		e.str(r.p, int(r.n))
	case C.K_STRFAIL:
		return e.strFail(o)
	case C.K_INT:
		e.out = strconv.AppendInt(e.out, int64(r.ll), 10)
	case C.K_BIGINT:
		return e.bigInt(o)
	case C.K_FLOAT:
		e.float(r)
	case C.K_DICT, C.K_LIST, C.K_TUPLE:
		return e.container(idx, depth)
	default:
		return e.other(idx, depth)
	}
	return true
}

func (e *enc) enter(o *C.PyObject, depth int) bool {
	if depth > maxDepth {
		return e.fail(2, "maximum recursion depth exceeded while encoding a JSON object")
	}
	id := uintptr(unsafe.Pointer(o))
	for _, p := range e.path {
		if p == id {
			return e.fail(1, "Circular reference detected")
		}
	}
	e.path = append(e.path, id)
	return true
}

func (e *enc) leave() { e.path = e.path[:len(e.path)-1] }

func (e *enc) container(idx, depth int) bool {
	o, kind, n := e.objs[idx], e.info[idx].kind, int(e.info[idx].n)
	if !e.enter(o, depth) {
		return false
	}
	defer e.leave()
	isDict := kind == C.K_DICT
	want := n
	if isDict {
		want = 2 * n
	}
	if want == 0 {
		if isDict {
			e.out = append(e.out, '{', '}')
		} else {
			e.out = append(e.out, '[', ']')
		}
		return true
	}
	base := len(e.objs)
	e.grow(want)
	got := int(C.z0_fill(o, C.int(kind), &e.objs[base], &e.info[base], C.Py_ssize_t(want), &e.owned))
	owned := e.owned != 0
	defer func() { // slots base..base+got stay valid: nested calls only ever append above them
		if owned {
			C.z0_release(&e.objs[base], C.Py_ssize_t(got))
		}
		e.objs, e.info = e.objs[:base], e.info[:base]
	}()
	if isDict {
		e.out = append(e.out, '{')
		for i := 0; i < got; i += 2 {
			if i > 0 {
				e.out = append(e.out, ',', ' ')
			}
			if !e.key(base + i) {
				return false
			}
			e.out = append(e.out, ':', ' ')
			if !e.value(base+i+1, depth+1) {
				return false
			}
		}
		e.out = append(e.out, '}')
		return true
	}
	e.out = append(e.out, '[')
	for i := 0; i < got; i++ {
		if i > 0 {
			e.out = append(e.out, ',', ' ')
		}
		if !e.value(base+i, depth+1) {
			return false
		}
	}
	e.out = append(e.out, ']')
	return true
}

// other: default(obj) (it is str), then encode its result.
func (e *enc) other(idx, depth int) bool {
	o := e.objs[idx]
	if !e.enter(o, depth) {
		return false
	}
	defer e.leave()
	res := C.z0_call(e.def, o)
	if res == nil {
		return false
	}
	defer C.z0_decref(res)
	base := len(e.objs)
	e.grow(1)
	e.objs[base] = res // res stays alive for this call
	e.classify(base, 1)
	ok := e.value(base, depth+1)
	e.objs, e.info = e.objs[:base], e.info[:base]
	return ok
}

func run(obj, def *C.PyObject, line bool) (res *C.PyObject) {
	// Pin the calling (Python) thread to its Go M so later calls skip the foreign-thread attach/detach (needm/dropm).
	runtime.LockOSThread()
	e := pool.Get().(*enc)
	e.out, e.def, e.line, e.sur = e.out[:0], def, line, false
	e.objs, e.info, e.path = e.objs[:0], e.info[:0], e.path[:0]
	defer func() {
		if r := recover(); r != nil {
			e.fail(3, "z0codec internal error")
			res = nil
		}
		for i := range e.objs {
			e.objs[i] = nil
		}
		if cap(e.out) <= 1<<20 {
			pool.Put(e)
		}
	}()
	e.grow(1)
	e.objs[0] = obj // borrowed from the caller
	e.classify(0, 1)
	if !e.value(0, 0) {
		return nil
	}
	if line {
		e.out = append(e.out, '\n')
		return C.z0_mkbytes((*C.char)(unsafe.Pointer(&e.out[0])), C.Py_ssize_t(len(e.out)))
	}
	s := 0
	if e.sur {
		s = 1
	}
	if len(e.out) == 0 {
		e.out = append(e.out, 0)
		return C.z0_mkstr((*C.char)(unsafe.Pointer(&e.out[0])), 0, C.int(s))
	}
	return C.z0_mkstr((*C.char)(unsafe.Pointer(&e.out[0])), C.Py_ssize_t(len(e.out)), C.int(s))
}

//export z0_dumps
func z0_dumps(obj, def *C.PyObject) *C.PyObject { return run(obj, def, false) }

//export z0_line
func z0_line(obj, def *C.PyObject) *C.PyObject { return run(obj, def, true) }

func main() {}
