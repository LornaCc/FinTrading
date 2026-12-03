"""Present persisted checks without treating an older verifier as the current standard."""

CURRENT_VERIFICATION_VERSION = 'numeric-chain-v3'


def present_verification(value):
    if not isinstance(value, dict):
        return value
    result = dict(value)
    if result.get('verification_version') == CURRENT_VERIFICATION_VERSION:
        return result
    result['original_all_checks_passed'] = result.get('original_all_checks_passed', result.get('all_checks_passed'))
    result['all_checks_passed'] = False
    result['verification_status'] = 'legacy_unchecked'
    result['legacy_note'] = '历史核验记录尚未按当前数值证据链规则重新核验；原结果保留，不作为新版核验通过。'
    problems = [problem for problem in result.get('problems') or []
                if not isinstance(problem, dict) or problem.get('where') != 'verification_version']
    result['problems'] = [*problems, {'where': 'verification_version', 'status': 'pending',
                                    'reason': result['legacy_note']}]
    return result
