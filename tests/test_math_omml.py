"""TeX -> MathML -> OMML. The formulas are general textbook ones, written for these tests."""
import random

import pytest
from efb_proofreader import math_omml as M
from efb_proofreader.math_omml import MathError
from lxml import etree

NS = {"m": M.OMML_NS, "w": M.WORD_NS, "h": M.MATHML_NS}

GOOD = {
    "fraction": r"v=\frac{s}{t}+\dfrac{1}{2}+{a \over b}",
    "roots": r"\sqrt{x^2+y^2}+\sqrt[3]{\frac{a}{b}}",
    "scripts": r"x_1+x^2+x_1^2+x_{n+1}^{k-1}+e^{-x^2}",
    "pre-scripts": r"{}^{14}_{6}\mathrm{C}+{}_2F_1(a,b;c;z)",
    "accents": r"\hat{\mathbf{n}}+\bar{x}+\overline{AB}+\tilde{f}+\dot{q}+\ddot{q}+\vec{p}+\widehat{xyz}+\underline{u}+\overbrace{a+b}^{n}+\underbrace{c+d}_{m}",
    "bold": r"\mathbf{F}=q\mathbf{E},\ \boldsymbol{\sigma}\cdot\bm{E},\ \boldsymbol{\Omega}+\bm{\nabla}+\mathbf{\Phi}",
    "greek": r"\alpha\beta\gamma\Gamma\varGamma\varepsilon\epsilon\vartheta\theta\varphi\phi\varrho\varsigma\varpi\Omega",
    "nabla": r"\nabla\cdot\mathbf{E}=\frac{\rho}{\varepsilon_0},\quad \nabla\times\mathbf{B}=\mu_0\mathbf{J},\quad \nabla^2 u=0",
    "partial": r"\frac{\partial^2 u}{\partial x^2}-\left.\frac{\partial u}{\partial r}\right|_{r=R}",
    "integrals": r"\int_0^\infty f(x)\,dx+\iint_S g\,dS+\iiint_V h\,dV+\oint_C \mathbf{F}\cdot d\mathbf{l}+\oiint_S\mathbf{B}\cdot d\mathbf{S}",
    "limits": r"\int\limits_{0}^{1}x\,dx+\sum\nolimits_{i} a_i",
    "sums": r"\sum_{n=1}^{\infty}\sum_{m=0}^{n}a_{nm}r^n+\prod_{k=1}^{N}\left(1-\frac{x}{x_k}\right)+b",
    "legendre": r"P_n^m(\cos\theta)=(-1)^m\sin^m\theta\,\frac{d^m}{d(\cos\theta)^m}P_n(\cos\theta)",
    "harmonics": r"Y_{nm}(\theta,\phi)=\sqrt{\frac{2n+1}{4\pi}\frac{(n-m)!}{(n+m)!}}\,P_n^m(\cos\theta)e^{im\phi}",
    "matrix": r"\mathbf{A}=\begin{pmatrix}a_{11}&a_{12}\\a_{21}&\end{pmatrix},\ \det\mathbf{A}=\begin{vmatrix}a&b\\c&d\end{vmatrix}",
    "cases": r"f(x)=\begin{cases}0&(x<0\text{ のとき})\\\frac{x}{2}&\text{それ以外}\end{cases}",
    "aligned": r"\begin{aligned}a&=b+c\\&=\frac{d}{e}-f\end{aligned}",
    "numbered lines": r"\begin{align}a&=b\tag{1.1}\\c&=\frac{d}{e}\tag{1.2}\end{align}",
    "number": r"E=mc^2\tag{2.7}",
    "delimiters": r"\left[\left\{\left\langle\frac{a}{b}\right\rangle\right\}\right]+\left\|x\right\|+\left(a\middle|\frac{b}{c}\right)+\bigl(\tfrac12\bigr)",
    "text": r"\text{速さ }v=\text{ただし $t>0$ の場合 \textbf{太字}}",
    "spaces": r"a\,b\:c\;d\quad e\qquad f\!g\ h~i",
    "primes": r"f'(x)+f''(x)+f'^2+x_1'+r^{\prime}",
    "units": r"v=0.33\,\mathrm{m/s},\ 10\,\mathrm{\mu V},\ 2.5\times10^{-3}\,\Omega\cdot\mathrm{cm}^2,\ 5\,µ\mathrm{m}\ne5\,μ\mathrm{m}",
    "functions": r"\ln\cos x+\log_{10}x+\lim_{x\to0}\frac{\sin x}{x}+\max_i a_i+\exp(-t/\tau)+\operatorname{div}\mathbf{E}",
    "alphabets": r"\mathcal{L}+\mathbb{R}+\mathfrak{g}+\mathsf{T}+\hbar\omega+\ell+\Re z",
    "binomial": r"\binom{n}{k}=\frac{n!}{k!\,(n-k)!}",
    "substack": r"\sum_{\substack{i=1\\i\ne j}}^{N}x_i",
    "box and strike": r"\boxed{E=mc^2}+\cancel{x}",
    "signs": r"-a+(-b)=\pm c,\ \{1,\ldots,n\},\ x\to-\infty",
    "array markup": r"\begin{aligned}a\&b&=c\#\\d&=\text{R\&D}\end{aligned}",
    "nested base": r"\overset{A}{\sum_{n}{}}+\overset{!}{=}+\overset{E}{\exp x}+\widehat{\sum}",
}

BAD = {
    r"\foo x": r"\foo", r"50% x": "%", r"\frac{a}": r"\frac", r"\left( x": None, r"\right)": None, "a}": None, "{a": None, r"x^a^b": None, "x^": None,
    r"\begin{foo}x\end{foo}": "foo", r"\begin{matrix}a\end{pmatrix}": None, r"\begin{array}{c|c}1&2\end{array}": None, "": None, "a\x07": None,
    r"\text{\foo}": r"\foo", r"\mathbb{α}": None, "\\": None, r"\color{red}x": r"\color", r"\hat": r"\hat",
}


def omml(tex, **options):
    return M.tex_to_omml(tex, **options)


def runs(root, text):
    return [r for r in root.iter(f"{{{M.OMML_NS}}}r") if "".join(r.itertext()) == text]


def style(run):
    return run.find("m:rPr/m:sty", NS).get(f"{{{M.OMML_NS}}}val")


@pytest.mark.parametrize("tex", GOOD.values(), ids=GOOD.keys())
def test_roundtrip(tex):
    result = M.check_roundtrip(tex)
    assert result.ok, result.message
    assert result.omml and not any(s.startswith("?") for s in result.omml)


@pytest.mark.parametrize("tex, named", BAD.items(), ids=[ascii(k) for k in BAD])
def test_errors_are_japanese_and_name_the_command(tex, named):
    with pytest.raises(MathError) as caught:
        M.tex_to_mathml(tex)
    message = str(caught.value)
    assert any("\u3040" <= c <= "\u30ff" for c in message)
    if named:
        assert named in message


def test_every_run_has_explicit_style_and_math_font():
    for tex in GOOD.values():
        root = omml(tex)
        for run in root.iter(f"{{{M.OMML_NS}}}r"):
            normal, sty = run.find("m:rPr/m:nor", NS), run.find("m:rPr/m:sty", NS)
            assert (normal is None) != (sty is None), etree.tostring(run)
            fonts = run.find("w:rPr/w:rFonts", NS)
            assert fonts.get(f"{{{M.WORD_NS}}}ascii") == "Cambria Math"
            if sty is not None:
                assert fonts.get(f"{{{M.WORD_NS}}}eastAsia") == "Cambria Math"


def test_styles_of_letters():
    root = omml(r"E+\mathrm{E}+\mathbf{B}+\bm{r}+\Omega+\varOmega+\sigma+\boldsymbol{\sigma}")
    letters = [(c, style(r)) for r in root.iter(f"{{{M.OMML_NS}}}r") for c in "".join(r.itertext()) if c not in "+ "]
    assert letters == [("E", "i"), ("E", "p"), ("B", "b"), ("r", "bi"), ("Ω", "p"), ("Ω", "i"), ("σ", "i"), ("σ", "bi")]


def test_integral_has_its_operand_and_limits():
    root = omml(r"\int_{0}^{\infty}\frac{f(x)}{x}\,dx=1")
    nary = root.find("m:nary", NS)
    assert nary.find("m:naryPr/m:chr", NS).get(f"{{{M.OMML_NS}}}val") == "∫"
    assert "".join(nary.find("m:sub", NS).itertext()) == "0" and "".join(nary.find("m:sup", NS).itertext()) == "∞"
    operand = "".join(nary.find("m:e", NS).itertext())
    assert "x" in operand and operand.rstrip().endswith("dx") and "=" not in operand


def test_sums_nest_and_stop_at_the_next_term():
    root = omml(r"\sum_{n=1}^{N}\sum_{m=0}^{n}a_{nm}+b")
    outer = root.find("m:nary", NS)
    assert outer.find("m:e/m:nary", NS) is not None
    assert "b" not in "".join(outer.itertext())


def test_equation_number_goes_to_the_right_margin():
    root = omml(r"E=mc^2\tag{2.7}")
    array = root.find("m:eqArr", NS)
    assert array.find("m:eqArrPr/m:maxDist", NS).get(f"{{{M.OMML_NS}}}val") == "1"
    assert "".join(array.itertext()).endswith("#(2.7)")
    assert "#" not in "".join(omml(r"E=mc^2\tag{2.7}", number_right=False).itertext())


def test_ampersand_and_hash_survive():
    assert "a&b" in "".join(omml(GOOD["array markup"]).itertext())
    assert omml(GOOD["array markup"]).find(".//m:eqArr", NS) is None  # Word drops them inside an equation array


def test_micro_sign_and_mu_stay_different():
    text = "".join(omml(r"5\,µ\mathrm{m}\ne5\,μ\mathrm{m}").itertext())
    assert "µ" in text and "μ" in text


def test_preview_is_plain_mathml():
    root = etree.fromstring(M.tex_to_mathml(GOOD["harmonics"]))
    assert root.tag == f"{{{M.MATHML_NS}}}math"
    text = "".join(root.itertext())
    assert not any(0xE000 <= ord(c) <= 0xF8FF or ord(c) >= 0xF0000 for c in text)
    assert all(not name.lower().startswith("on") for node in root.iter() for name in node.attrib)


def test_markup_in_text_is_escaped():
    tex = r"\text{<script>x</script>}+a<b"
    assert "<script" not in M.tex_to_mathml(tex)
    assert M.check_roundtrip(tex).ok


def test_word_may_replace_characters_when_saving():
    """Word stores a hyphen for the minus sign and an apostrophe for the prime; the comparison accepts that."""
    root = omml(r"f'(x)-1")
    before = M.omml_sequence(root)
    for t in root.iter(f"{{{M.OMML_NS}}}t"):
        t.text = t.text.replace("−", "-").replace("′", "'")
    assert M.omml_sequence(root) == before


def test_comparison_notices_a_lost_symbol_and_a_changed_style():
    root = omml(r"\mathbf{E}=\sigma")
    before = M.omml_sequence(root)
    run = runs(root, "E")[0]
    run.find("m:rPr/m:sty", NS).set(f"{{{M.OMML_NS}}}val", "i")
    assert M.omml_sequence(root) != before
    run.getparent().remove(run)
    assert len(M.omml_sequence(root)) == len(before) - 1


def test_long_formula_is_estimated_wider():
    short, _ = M.estimated_width(M.tex_to_mathml("a=b"))
    long, breakable = M.estimated_width(M.tex_to_mathml("a=" + "+".join(["b_{12}"] * 30)))
    assert breakable and long > 10 * short


def test_random_formulas_never_lose_a_symbol():
    rnd = random.Random(20)
    leaf = ["x", "2", "3.5", r"\alpha", r"\nabla", r"\infty", r"\mathbf{E}", r"\bm{r}", r"\text{箱 }", "µ", r"\mathrm{max}", "f'", "n!", r"\&", "{}", "d"]
    glue = ["+", "-", "=", r"\cdot ", ",", r"\,", r"\quad ", "/", "|", "(", ")", "["]

    def make(depth):
        if depth <= 0:
            return rnd.choice(leaf)
        a, b, c = (make(depth - 1) for _ in range(3))
        return rnd.choice([
            a + rnd.choice(glue) + b, a + rnd.choice(glue) + b + rnd.choice(glue) + c, rf"\frac{{{a}}}{{{b}}}", f"{{{a}}}_{{{b}}}^{{{c}}}", rf"\sqrt[3]{{{a}}}",
            rf"\int_{{{a}}}^{{{b}}}{c}\,dx", rf"\sum_{{{a}}}{b}", rf"\left({a}\right|", rf"\begin{{aligned}}{a}&{b}\\&{c}\end{{aligned}}",
            rf"\begin{{pmatrix}}{a}&{b}\\{c}&\end{{pmatrix}}", rf"\hat{{{a}}}", rf"\overline{{{a}}}", rf"\sin {a}", rf"\lim_{{{a}}}{b}", rf"\boldsymbol{{{a}}}"])

    for _ in range(400):
        tex = make(rnd.randint(1, 4))
        result = M.check_roundtrip(tex)
        assert result.ok, (tex, result.message)
