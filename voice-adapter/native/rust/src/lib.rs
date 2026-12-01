//! z0codec_rs: json.dumps(obj, ensure_ascii=False, default=str), byte-identical to CPython's C encoder.
//! dumps(obj) -> str, line(obj) -> bytes (dumps + "\n", UTF-8). Writes straight into one String; no serde.
use pyo3::exceptions::{PyTypeError, PyUnicodeEncodeError, PyValueError};
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyString};
use std::fmt::Write;
use std::os::raw::c_char;
use std::ptr;

type Out = PyResult<()>;

fn fetch(py: Python<'_>) -> PyErr {
    PyErr::take(py).unwrap_or_else(|| PyValueError::new_err("encoder failed without an exception"))
}

/// JSON string for `s`: only `"` `\` and C0 controls are escaped, every other byte passes through.
fn push_json_str(out: &mut String, s: &str) {
    out.push('"');
    let mut run = 0;
    for (i, &b) in s.as_bytes().iter().enumerate() {
        if b >= 0x20 && b != b'"' && b != b'\\' {
            continue;
        }
        out.push_str(&s[run..i]); // i is an ASCII boundary
        run = i + 1;
        match b {
            b'"' => out.push_str("\\\""),
            b'\\' => out.push_str("\\\\"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            b'\t' => out.push_str("\\t"),
            0x08 => out.push_str("\\b"),
            0x0c => out.push_str("\\f"),
            _ => {
                let _ = write!(out, "\\u{:04x}", b);
            }
        }
    }
    out.push_str(&s[run..]);
    out.push('"');
}

/// The UTF-8 of a str object; a lone surrogate raises UnicodeEncodeError (a ValueError).
unsafe fn utf8<'a>(py: Python<'_>, s: *mut ffi::PyObject) -> PyResult<&'a str> {
    let mut n: ffi::Py_ssize_t = 0;
    let p = ffi::PyUnicode_AsUTF8AndSize(s, &mut n);
    if p.is_null() {
        return Err(fetch(py));
    }
    Ok(std::str::from_utf8_unchecked(std::slice::from_raw_parts(p as *const u8, n as usize)))
}

/// float.__repr__ text (what stdlib uses), with NaN / Infinity / -Infinity.
unsafe fn push_float(out: &mut String, x: f64) {
    if x.is_nan() {
        out.push_str("NaN");
    } else if x.is_infinite() {
        out.push_str(if x > 0.0 { "Infinity" } else { "-Infinity" });
    } else {
        let p = ffi::PyOS_double_to_string(x, b'r' as c_char, 0, ffi::Py_DTSF_ADD_DOT_0, ptr::null_mut());
        out.push_str(std::ffi::CStr::from_ptr(p).to_str().unwrap_or("0.0"));
        ffi::PyMem_Free(p as *mut _);
    }
}

/// int.__repr__ text, never a subclass's repr (IntEnum, bool).
unsafe fn push_int(py: Python<'_>, out: &mut String, o: *mut ffi::PyObject) -> Out {
    let mut overflow = 0;
    let v = ffi::PyLong_AsLongLongAndOverflow(o, &mut overflow);
    if overflow == 0 {
        if v == -1 && !ffi::PyErr_Occurred().is_null() {
            return Err(fetch(py));
        }
        let _ = write!(out, "{}", v);
        return Ok(());
    }
    let repr = (*ptr::addr_of_mut!(ffi::PyLong_Type)).tp_repr.unwrap()(o);
    if repr.is_null() {
        return Err(fetch(py));
    }
    let r = utf8(py, repr).map(|s| out.push_str(s));
    ffi::Py_DECREF(repr);
    r
}

/// A dict key as a JSON object key, converted like stdlib (True -> "true", None -> "null", 2.5 -> "2.5").
unsafe fn push_key(py: Python<'_>, out: &mut String, k: *mut ffi::PyObject) -> Out {
    if ffi::PyUnicode_Check(k) != 0 {
        push_json_str(out, utf8(py, k)?);
        return Ok(());
    }
    out.push('"');
    if ffi::PyFloat_Check(k) != 0 {
        push_float(out, ffi::PyFloat_AS_DOUBLE(k));
    } else if k == ffi::Py_True() {
        out.push_str("true");
    } else if k == ffi::Py_False() {
        out.push_str("false");
    } else if k == ffi::Py_None() {
        out.push_str("null");
    } else if ffi::PyLong_Check(k) != 0 {
        push_int(py, out, k)?;
    } else {
        let name = std::ffi::CStr::from_ptr((*ffi::Py_TYPE(k)).tp_name).to_string_lossy().into_owned();
        return Err(PyTypeError::new_err(format!("keys must be str, int, float, bool or None, not {name}")));
    }
    out.push('"');
    Ok(())
}

struct Enc<'py> {
    py: Python<'py>,
    out: String,
    stack: Vec<*mut ffi::PyObject>, // containers being encoded, for cycle detection
}

impl Enc<'_> {
    unsafe fn value(&mut self, o: *mut ffi::PyObject) -> Out {
        let py = self.py;
        if ffi::PyUnicode_Check(o) != 0 {
            push_json_str(&mut self.out, utf8(py, o)?);
        } else if o == ffi::Py_None() {
            self.out.push_str("null");
        } else if o == ffi::Py_True() {
            self.out.push_str("true");
        } else if o == ffi::Py_False() {
            self.out.push_str("false");
        } else if ffi::PyLong_Check(o) != 0 {
            push_int(py, &mut self.out, o)?;
        } else if ffi::PyFloat_Check(o) != 0 {
            push_float(&mut self.out, ffi::PyFloat_AS_DOUBLE(o));
        } else if ffi::PyList_Check(o) != 0 || ffi::PyTuple_Check(o) != 0 || ffi::PyDict_Check(o) != 0 {
            self.container(o)?;
        } else {
            // default=str: any other object is encoded as str(obj)
            let s = ffi::PyObject_Str(o);
            if s.is_null() {
                return Err(fetch(py));
            }
            let r = utf8(py, s).map(|t| push_json_str(&mut self.out, t));
            ffi::Py_DECREF(s);
            r?;
        }
        Ok(())
    }

    unsafe fn container(&mut self, o: *mut ffi::PyObject) -> Out {
        if self.stack.contains(&o) {
            return Err(PyValueError::new_err("Circular reference detected"));
        }
        if ffi::Py_EnterRecursiveCall(c" while encoding a JSON object".as_ptr()) != 0 {
            return Err(fetch(self.py));
        }
        self.stack.push(o);
        let r = if ffi::PyDict_Check(o) != 0 { self.dict(o) } else { self.seq(o) };
        self.stack.pop();
        ffi::Py_LeaveRecursiveCall();
        r
    }

    unsafe fn seq(&mut self, o: *mut ffi::PyObject) -> Out {
        let is_list = ffi::PyList_Check(o) != 0;
        self.out.push('[');
        let mut i = 0;
        // the size is re-read each step: a __str__ may mutate the list under us
        while i < (if is_list { ffi::PyList_GET_SIZE(o) } else { ffi::PyTuple_GET_SIZE(o) }) {
            let item = if is_list { ffi::PyList_GET_ITEM(o, i) } else { ffi::PyTuple_GET_ITEM(o, i) };
            if i > 0 {
                self.out.push_str(", ");
            }
            ffi::Py_INCREF(item);
            let r = self.value(item);
            ffi::Py_DECREF(item);
            r?;
            i += 1;
        }
        self.out.push(']');
        Ok(())
    }

    unsafe fn dict(&mut self, o: *mut ffi::PyObject) -> Out {
        self.out.push('{');
        let mut first = true;
        if ffi::Py_TYPE(o) == ptr::addr_of_mut!(ffi::PyDict_Type) {
            let (mut pos, mut k, mut v) = (0, ptr::null_mut(), ptr::null_mut());
            while ffi::PyDict_Next(o, &mut pos, &mut k, &mut v) != 0 {
                ffi::Py_INCREF(k);
                ffi::Py_INCREF(v);
                let r = self.pair(k, v, &mut first);
                ffi::Py_DECREF(k);
                ffi::Py_DECREF(v);
                r?;
            }
        } else {
            // dict subclass: iterate its items() like stdlib
            let items = ffi::PyMapping_Items(o);
            if items.is_null() {
                return Err(fetch(self.py));
            }
            let r = (0..ffi::PyList_GET_SIZE(items)).try_for_each(|i| {
                let kv = ffi::PyList_GET_ITEM(items, i);
                self.pair(ffi::PyTuple_GET_ITEM(kv, 0), ffi::PyTuple_GET_ITEM(kv, 1), &mut first)
            });
            ffi::Py_DECREF(items);
            r?;
        }
        self.out.push('}');
        Ok(())
    }

    unsafe fn pair(&mut self, k: *mut ffi::PyObject, v: *mut ffi::PyObject, first: &mut bool) -> Out {
        if !*first {
            self.out.push_str(", ");
        }
        *first = false;
        push_key(self.py, &mut self.out, k)?;
        self.out.push_str(": ");
        self.value(v)
    }
}

fn encode(obj: &Bound<'_, PyAny>) -> PyResult<String> {
    let mut e = Enc { py: obj.py(), out: String::with_capacity(256), stack: Vec::new() };
    unsafe { e.value(obj.as_ptr())? };
    Ok(e.out)
}

/// dumps(obj) -> str. A lone surrogate cannot live in a Rust String, so that rare input goes through stdlib.
#[pyfunction]
fn dumps<'py>(py: Python<'py>, obj: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    match encode(obj) {
        Ok(s) => Ok(PyString::new(py, &s).into_any()),
        Err(e) if e.is_instance_of::<PyUnicodeEncodeError>(py) => {
            let kw = PyDict::new(py);
            kw.set_item("ensure_ascii", false)?;
            kw.set_item("default", py.get_type::<PyString>())?;
            py.import("json")?.call_method("dumps", (obj,), Some(&kw))
        }
        Err(e) => Err(e),
    }
}

/// line(obj) -> bytes: dumps(obj) + "\n" as UTF-8; a lone surrogate raises UnicodeEncodeError (a ValueError).
#[pyfunction]
fn line<'py>(py: Python<'py>, obj: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyBytes>> {
    let mut s = encode(obj)?;
    s.push('\n');
    Ok(PyBytes::new(py, s.as_bytes()))
}

#[pymodule]
fn z0codec_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dumps, m)?)?;
    m.add_function(wrap_pyfunction!(line, m)?)
}
