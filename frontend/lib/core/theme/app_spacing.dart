/// Spacing scale: 4 · 8 · 12 · 16 · 20 · 28 · 36. Screen gutter is 20.
abstract final class AppSpacing {
  static const double xs = 4;
  static const double sm = 8;
  static const double smd = 12;
  static const double md = 16;
  static const double gutter = 20;
  static const double lg = 28;
  static const double xl = 36;

  /// Space between top-level sections of a screen.
  static const double section = 32;

  /// Space between a tab body's last item and the floating tab bar. The bar's
  /// own height arrives separately as MediaQuery.padding.bottom.
  static const double navClearance = 24;
}
