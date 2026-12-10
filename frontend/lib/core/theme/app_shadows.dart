import 'package:flutter/widgets.dart';

import 'app_colors.dart';

/// Shadows are tinted with the palette's shadow hue and come from one light
/// source (above). Dark mode uses hairlines instead, so every set is empty there.
abstract final class AppShadows {
  static List<BoxShadow> _ifLight(List<BoxShadow> shadows) => AppColors.isDark ? const [] : shadows;

  static List<BoxShadow> get flat => _ifLight([
        BoxShadow(color: AppColors.shadow.withValues(alpha: 0.06), offset: const Offset(0, 1), blurRadius: 2),
      ]);

  static List<BoxShadow> get card => _ifLight([
        BoxShadow(color: AppColors.shadow.withValues(alpha: 0.05), offset: const Offset(0, 1), blurRadius: 2),
        BoxShadow(color: AppColors.shadow.withValues(alpha: 0.10), offset: const Offset(0, 12), blurRadius: 28, spreadRadius: -14),
      ]);

  static List<BoxShadow> get sheetLight => _ifLight([
        BoxShadow(color: AppColors.shadow.withValues(alpha: 0.18), offset: const Offset(0, -12), blurRadius: 40, spreadRadius: -16),
      ]);

  static List<BoxShadow> get floatingNav => _ifLight([
        BoxShadow(color: AppColors.shadow.withValues(alpha: 0.08), offset: const Offset(0, -1), blurRadius: 0),
      ]);

  static const List<BoxShadow> none = [];
}
