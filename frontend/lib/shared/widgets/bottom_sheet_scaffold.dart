import 'package:flutter/material.dart';

import '../../core/theme/app_colors.dart';
import '../../core/theme/app_shadows.dart';
import '../../core/theme/app_radius.dart';
import '../../core/theme/app_spacing.dart';

/// Shows [child] as a modal bottom sheet: 28px top corners, drag handle,
/// surface colour, opened on the root navigator so it covers the tab bar.
Future<T?> showMiraveltSheet<T>(
  BuildContext context, {
  required Widget child,

  bool isScrollControlled = true,
}) {
  return showModalBottomSheet<T>(
    context: context,
    // Above the tab bar, not under it.
    useRootNavigator: true,
    isScrollControlled: isScrollControlled,
    backgroundColor: Colors.transparent,
    barrierColor: AppColors.scrimMedium,
    builder: (context) => MiraveltSheetChrome(child: child),
  );
}

class MiraveltSheetChrome extends StatelessWidget {
  const MiraveltSheetChrome({super.key, required this.child});

  final Widget child;


  @override
  Widget build(BuildContext context) {
    final viewInsetsBottom = MediaQuery.of(context).viewInsets.bottom;
    final maxHeight = MediaQuery.of(context).size.height * 0.9;
    return SafeArea(
      top: false,
      child: ConstrainedBox(
        constraints: BoxConstraints(maxHeight: maxHeight),
        child: Container(
          padding: EdgeInsets.fromLTRB(AppSpacing.gutter, 14, AppSpacing.gutter, AppSpacing.lg + viewInsetsBottom),
          decoration: BoxDecoration(
            color: AppColors.surface,
            border: Border(
              top: BorderSide(color: AppColors.hairline),
            ),
            borderRadius: const BorderRadius.vertical(top: Radius.circular(AppRadius.sheet)),
            boxShadow: AppShadows.sheetLight,
          ),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Center(
                child: Container(
                  width: 40,
                  height: 5,
                  margin: const EdgeInsets.only(bottom: 16),
                  decoration: BoxDecoration(
                    color: AppColors.surface3,
                    borderRadius: BorderRadius.circular(2),
                  ),
                ),
              ),
              Flexible(child: SingleChildScrollView(child: child)),
            ],
          ),
        ),
      ),
    );
  }
}
