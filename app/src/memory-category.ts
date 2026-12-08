export function isFamilyHistoryStatement(content: string): boolean {
  return /^(?:我(?:的)?|本人(?:的)?|家里(?:的)?)?(?:父亲|母亲|爸爸|妈妈|爸|妈|爷爷|奶奶|外公|外婆|祖父|祖母|哥哥|姐姐|弟弟|妹妹|儿子|女儿)(?:曾经|曾|以前|目前|现在)?(?:患有|患过|查出|确诊(?:为)?|有)[^，,。.!！？?；;：:\r\n]+[。.]?$/.test(content.trim())
}
