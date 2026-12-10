/// Radius scale: tighter on small inner elements, softer on containers.
/// 10 (chip, badge) · 14 (field, icon tile) · 16 (button) · 22 (card) · 28 (sheet, top only) · pill.
abstract final class AppRadius {
  static const double chip = 10;
  static const double field = 14;
  static const double button = 16;
  static const double card = 22;
  static const double sheet = 28;
  static const double pill = 100;
}
