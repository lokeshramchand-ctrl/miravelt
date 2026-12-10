import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../../core/network/api_exception.dart';
import '../../../core/theme/app_colors.dart';
import '../../../core/theme/app_spacing.dart';
import '../../../core/theme/app_typography.dart';
import '../../../shared/widgets/app_buttons.dart';
import '../../../shared/widgets/screen_back_header.dart';
import 'auth_controller.dart';

/// The backend's 403 detail for a correct password on an unverified account
/// (routers/auth.py EMAIL_NOT_VERIFIED_DETAIL).
bool isEmailNotVerified(Object? error) =>
    error is ApiHttpException && error.statusCode == 403 && error.message == 'Email address is not verified';

String _errorText(Object error) => error is ApiException ? error.message : 'Something went wrong. Please try again.';

/// Entry of the emailed verification code. [password] is held in memory only,
/// so a successful verify can sign straight in; without it, back to login.
class VerifyEmailScreen extends ConsumerStatefulWidget {
  const VerifyEmailScreen({super.key, required this.email, this.password});

  final String email;
  final String? password;

  @override
  ConsumerState<VerifyEmailScreen> createState() => _VerifyEmailScreenState();
}

class _VerifyEmailScreenState extends ConsumerState<VerifyEmailScreen> {
  final _formKey = GlobalKey<FormState>();
  final _codeController = TextEditingController();
  bool _busy = false;

  @override
  void dispose() {
    _codeController.dispose();
    super.dispose();
  }

  Future<void> _verify() async {
    if (!_formKey.currentState!.validate()) return;
    FocusScope.of(context).unfocus();
    final messenger = ScaffoldMessenger.of(context);
    setState(() => _busy = true);
    try {
      await ref.read(authRepositoryProvider).verifyEmail(email: widget.email, code: _codeController.text.trim());
    } catch (e) {
      if (mounted) setState(() => _busy = false);
      messenger.showSnackBar(SnackBar(content: Text(_errorText(e))));
      return;
    }
    final password = widget.password;
    if (password == null) {
      if (mounted) context.go('/login');
      messenger.showSnackBar(const SnackBar(content: Text('Email verified. Sign in to continue.')));
      return;
    }
    // The router leaves this screen once the sign-in lands.
    await ref.read(authControllerProvider.notifier).login(email: widget.email, password: password);
    final state = ref.read(authControllerProvider);
    if (state.hasError) {
      if (mounted) setState(() => _busy = false);
      messenger.showSnackBar(SnackBar(content: Text(_errorText(state.error!))));
    }
  }

  Future<void> _resend() async {
    final messenger = ScaffoldMessenger.of(context);
    try {
      await ref.read(authRepositoryProvider).resendVerification(email: widget.email);
      messenger.showSnackBar(const SnackBar(content: Text('A new code is on its way. You can request one a minute.')));
    } catch (e) {
      messenger.showSnackBar(SnackBar(content: Text(_errorText(e))));
    }
  }

  @override
  Widget build(BuildContext context) {
    return _AuthFormScaffold(
      formKey: _formKey,
      title: 'Check your email',
      subtitle: 'Enter the 8-character code we sent to ${widget.email}.',
      children: [
        const _Label('CODE'),
        const SizedBox(height: 8),
        _CodeField(controller: _codeController, onSubmitted: _verify),
        const SizedBox(height: 28),
        PrimaryPillButton(label: 'Verify', onPressed: _verify, loading: _busy),
        const SizedBox(height: 20),
        Center(
          child: TextButton(
            onPressed: _busy ? null : _resend,
            child: Text("Didn't get it? Send a new code", style: AppTypography.footnote12.copyWith(color: AppColors.accentDim)),
          ),
        ),
      ],
    );
  }
}

/// Forgot-password flow: request a code by email, then set a new password.
class ResetPasswordScreen extends ConsumerStatefulWidget {
  const ResetPasswordScreen({super.key, this.initialEmail});

  final String? initialEmail;

  @override
  ConsumerState<ResetPasswordScreen> createState() => _ResetPasswordScreenState();
}

class _ResetPasswordScreenState extends ConsumerState<ResetPasswordScreen> {
  final _formKey = GlobalKey<FormState>();
  late final _emailController = TextEditingController(text: widget.initialEmail);
  final _codeController = TextEditingController();
  final _passwordController = TextEditingController();
  final _confirmController = TextEditingController();
  bool _codeSent = false;
  bool _busy = false;
  bool _obscure = true;

  @override
  void dispose() {
    _emailController.dispose();
    _codeController.dispose();
    _passwordController.dispose();
    _confirmController.dispose();
    super.dispose();
  }

  Future<void> _submit() async {
    if (!_formKey.currentState!.validate()) return;
    FocusScope.of(context).unfocus();
    final messenger = ScaffoldMessenger.of(context);
    final repo = ref.read(authRepositoryProvider);
    final email = _emailController.text.trim().toLowerCase();
    setState(() => _busy = true);
    try {
      if (!_codeSent) {
        await repo.forgotPassword(email: email);
        if (mounted) setState(() => _codeSent = true);
      } else {
        await repo.resetPassword(email: email, code: _codeController.text.trim(), newPassword: _passwordController.text);
        if (mounted) context.go('/login');
        messenger.showSnackBar(const SnackBar(content: Text('Password updated. Sign in with your new password.')));
      }
    } catch (e) {
      messenger.showSnackBar(SnackBar(content: Text(_errorText(e))));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final field = AppTypography.body14.copyWith(color: AppColors.onDark);
    return _AuthFormScaffold(
      formKey: _formKey,
      title: 'Reset your password',
      subtitle: _codeSent
          ? 'If ${_emailController.text.trim()} has an account, a code is on its way. It expires in 15 minutes.'
          : "Enter your account's email and we'll send you a reset code.",
      children: [
        const _Label('EMAIL'),
        const SizedBox(height: 8),
        TextFormField(
          controller: _emailController,
          enabled: !_codeSent,
          style: field,
          keyboardType: TextInputType.emailAddress,
          autofillHints: const [AutofillHints.email],
          decoration: _decoration('you@example.com'),
          validator: (v) => v == null || !v.contains('@') ? 'Enter a valid email' : null,
        ),
        if (_codeSent) ...[
          const SizedBox(height: 18),
          const _Label('CODE'),
          const SizedBox(height: 8),
          _CodeField(controller: _codeController),
          const SizedBox(height: 18),
          const _Label('NEW PASSWORD'),
          const SizedBox(height: 8),
          TextFormField(
            controller: _passwordController,
            style: field,
            obscureText: _obscure,
            autofillHints: const [AutofillHints.newPassword],
            decoration: _decoration('At least 8 characters').copyWith(
              suffixIcon: IconButton(
                tooltip: _obscure ? 'Show password' : 'Hide password',
                icon: Icon(_obscure ? Icons.visibility_off_outlined : Icons.visibility_outlined, color: AppColors.onDarkFaint),
                onPressed: () => setState(() => _obscure = !_obscure),
              ),
            ),
            validator: (v) {
              if (v == null || v.length < 8) return 'Use at least 8 characters';
              if (v.length > 128) return 'Password is too long';
              return null;
            },
          ),
          const SizedBox(height: 18),
          const _Label('CONFIRM PASSWORD'),
          const SizedBox(height: 8),
          TextFormField(
            controller: _confirmController,
            style: field,
            obscureText: _obscure,
            decoration: _decoration('Re-enter your new password'),
            onFieldSubmitted: (_) => _submit(),
            validator: (v) => v != _passwordController.text ? "Passwords don't match" : null,
          ),
        ],
        const SizedBox(height: 28),
        PrimaryPillButton(label: _codeSent ? 'Set new password' : 'Send code', onPressed: _submit, loading: _busy),
      ],
    );
  }
}

class _AuthFormScaffold extends StatelessWidget {
  const _AuthFormScaffold({required this.formKey, required this.title, required this.subtitle, required this.children});

  final GlobalKey<FormState> formKey;
  final String title;
  final String subtitle;
  final List<Widget> children;

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: AppColors.ink900,
      body: SafeArea(
        child: SingleChildScrollView(
          padding: const EdgeInsets.symmetric(horizontal: AppSpacing.gutter),
          child: Form(
            key: formKey,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const SizedBox(height: 8),
                const ScreenBackHeader(),
                const SizedBox(height: 12),
                Text(title, style: AppTypography.bigHeadline26.copyWith(color: AppColors.onDark)),
                const SizedBox(height: 8),
                Text(subtitle, style: AppTypography.footnote15.copyWith(color: AppColors.onDarkMuted)),
                const SizedBox(height: 28),
                ...children,
                const SizedBox(height: 12),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

class _CodeField extends StatelessWidget {
  const _CodeField({required this.controller, this.onSubmitted});

  final TextEditingController controller;
  final VoidCallback? onSubmitted;

  @override
  Widget build(BuildContext context) {
    return TextFormField(
      controller: controller,
      style: AppTypography.body14.copyWith(color: AppColors.onDark, letterSpacing: 4),
      textCapitalization: TextCapitalization.characters,
      autocorrect: false,
      autofillHints: const [AutofillHints.oneTimeCode],
      inputFormatters: [FilteringTextInputFormatter.allow(RegExp('[A-Za-z0-9]')), LengthLimitingTextInputFormatter(8)],
      decoration: _decoration('ABCD2345'),
      onFieldSubmitted: onSubmitted == null ? null : (_) => onSubmitted!(),
      validator: (v) => v == null || v.trim().length != 8 ? 'Enter the 8-character code' : null,
    );
  }
}

class _Label extends StatelessWidget {
  const _Label(this.text);
  final String text;

  @override
  Widget build(BuildContext context) => Text(text, style: AppTypography.microLabel11.copyWith(color: AppColors.onDarkFaint));
}

InputDecoration _decoration(String hint) {
  return InputDecoration(
    hintText: hint,
    hintStyle: AppTypography.body14.copyWith(color: AppColors.onDarkFaint),
    filled: true,
    fillColor: AppColors.ink850,
    contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 14),
    border: OutlineInputBorder(borderRadius: BorderRadius.circular(12), borderSide: BorderSide(color: AppColors.hairlineDark)),
    enabledBorder: OutlineInputBorder(borderRadius: BorderRadius.circular(12), borderSide: BorderSide(color: AppColors.hairlineDark)),
    focusedBorder: OutlineInputBorder(borderRadius: BorderRadius.circular(12), borderSide: BorderSide(color: AppColors.accent)),
    errorBorder: OutlineInputBorder(borderRadius: BorderRadius.circular(12), borderSide: BorderSide(color: AppColors.rose)),
  );
}
