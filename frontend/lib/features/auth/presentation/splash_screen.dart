import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../core/theme/app_colors.dart';
import '../../../core/theme/app_typography.dart';
import '../../../shared/widgets/app_buttons.dart';
import 'auth_controller.dart';

class SplashScreen extends ConsumerWidget {
  const SplashScreen({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    // Routing off of auth state happens in the router's redirect (see
    // app_router.dart) - this screen is purely the loading visual while
    // authControllerProvider resolves.
    final auth = ref.watch(authControllerProvider);
    final unreachable = !auth.isLoading && auth.hasError && !auth.hasValue;

    return Scaffold(
      backgroundColor: AppColors.bg,
      body: Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            // Wordmark only - the app's logo mark is deliberately not shown
            // inside the app (it lives on the launcher icon alone).
            Text('Miravelt', style: AppTypography.wordmark.copyWith(color: AppColors.text)),
            const SizedBox(height: 28),
            if (unreachable) ...[
              Text("Couldn't reach Miravelt.", style: AppTypography.caption.copyWith(color: AppColors.textMuted)),
              const SizedBox(height: 16),
              PrimaryPillButton(
                label: 'Try again',
                expand: false,
                onPressed: () => ref.invalidate(authControllerProvider),
              ),
              const SizedBox(height: 10),
              // Otherwise a long outage leaves no way to switch accounts.
              SecondaryPillButton(
                label: 'Sign out',
                expand: false,
                foreground: AppColors.textMuted,
                borderColor: AppColors.hairline,
                onPressed: () => ref.read(authControllerProvider.notifier).logout(),
              ),
            ] else
              SizedBox(
                width: 22,
                height: 22,
                child: CircularProgressIndicator(strokeWidth: 2.2, color: AppColors.accent),
              ),
          ],
        ),
      ),
    );
  }
}
